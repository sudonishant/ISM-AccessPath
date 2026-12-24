#!/usr/bin/env python3
"""
AccessPath - IIT (ISM) Dhanbad Accessibility Backend Server
Provides real-time cross-device synchronization for places, reviews,
floor status, and campus admin notices.
"""

import hmac
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
DATA_FILE = os.path.join(DATA_DIR, "places.json")
USERS_FILE = os.path.join(DATA_DIR, "users.json")
NOTIFICATIONS_FILE = os.path.join(DATA_DIR, "notifications.json")
HAZARDS_FILE = os.path.join(DATA_DIR, "hazards.json")
PORT = int(os.environ.get("ACCESSPATH_PORT", "8080"))
HOST = os.environ.get("ACCESSPATH_HOST", "127.0.0.1")

MAX_BODY_BYTES = 1_048_576  # 1 MB
RATE_LIMIT_WINDOW_SEC = 60
RATE_LIMIT_MAX_REQUESTS = 120
_RATE_LIMIT_BUCKETS: dict[str, list[float]] = {}
_DATA_LOCK = threading.Lock()

os.makedirs(DATA_DIR, exist_ok=True)


def _cors_origin() -> str:
    return os.environ.get("ACCESSPATH_CORS_ORIGIN", "http://127.0.0.1:8080")


def _get_api_token() -> str:
    return os.environ.get("ACCESSPATH_API_TOKEN", "").strip()


def _get_admin_token() -> str:
    return os.environ.get("ACCESSPATH_ADMIN_TOKEN", "").strip()


def _extract_bearer_token(headers) -> str:
    auth = headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _is_valid_admin(headers) -> bool:
    admin_tok = _get_admin_token()
    if not admin_tok:
        return False
    token = _extract_bearer_token(headers)
    return bool(token) and hmac.compare_digest(token, admin_tok)


def _is_valid_client(headers) -> bool:
    if _is_valid_admin(headers):
        return True
    api_tok = _get_api_token()
    if not api_tok:
        return False
    token = _extract_bearer_token(headers)
    return bool(token) and hmac.compare_digest(token, api_tok)


def _check_rate_limit(client_ip: str) -> bool:
    now = time.monotonic()
    with _DATA_LOCK:
        bucket = _RATE_LIMIT_BUCKETS.get(client_ip, [])
        cutoff = now - RATE_LIMIT_WINDOW_SEC
        bucket = [t for t in bucket if t > cutoff]
        if len(bucket) >= RATE_LIMIT_MAX_REQUESTS:
            _RATE_LIMIT_BUCKETS[client_ip] = bucket
            return False
        bucket.append(now)
        _RATE_LIMIT_BUCKETS[client_ip] = bucket
        return True


def load_data(filepath: str, default):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[Error loading {filepath}]: {e}")
    return default


def save_data(filepath: str, data) -> None:
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


class _PayloadError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class SyncHandler(BaseHTTPRequestHandler):
    def _send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", _cors_origin())
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def _read_json_body(self) -> dict:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError:
            raise _PayloadError(400, "Invalid Content-Length header")

        if length < 0:
            raise _PayloadError(400, "Invalid Content-Length header")
        if length > MAX_BODY_BYTES:
            raise _PayloadError(413, "Request payload too large")
        if length == 0:
            return {}

        raw = self.rfile.read(length)
        try:
            decoded = raw.decode("utf-8")
            parsed = json.loads(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _PayloadError(400, "Malformed JSON payload")

        if not isinstance(parsed, dict):
            raise _PayloadError(400, "JSON body must be an object")
        return parsed

    def _send_json_response(self, status_code: int, data: dict):
        self.send_response(status_code)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _require_client_auth(self) -> bool:
        if not _get_api_token() and not _get_admin_token():
            self._send_json_response(503, {"error": "Server authentication is not configured"})
            return False
        if not _is_valid_client(self.headers):
            self._send_json_response(401, {"error": "Unauthorized: valid Bearer token required"})
            return False
        return True

    def _require_admin_auth(self) -> bool:
        if not _get_admin_token():
            self._send_json_response(503, {"error": "Admin authentication is not configured"})
            return False
        if not _is_valid_admin(self.headers):
            self._send_json_response(403, {"error": "Forbidden: admin Bearer token required"})
            return False
        return True

    def _enforce_rate_limit(self) -> bool:
        ip = self.client_address[0] if self.client_address else "unknown"
        if not _check_rate_limit(ip):
            self._send_json_response(429, {"error": "Too many requests"})
            return False
        return True

    def _req_path(self) -> str:
        clean = urlparse(self.path).path.rstrip("/")
        return clean if clean else "/"

    def do_GET(self):
        if not self._enforce_rate_limit():
            return
        req_path = self._req_path()

        # APK Direct Download Endpoint (safe path containment check)
        if req_path in ["/download/apk", "/api/download/apk", "/AccessPath_IIT_ISM_Dhanbad.apk"]:
            repo_root = Path(__file__).resolve().parent.parent
            apk_candidate = Path(
                os.environ.get(
                    "ACCESSPATH_APK_PATH",
                    str(repo_root / "build" / "app" / "outputs" / "flutter-apk" / "app-release.apk"),
                )
            ).resolve()
            if apk_candidate.is_relative_to(repo_root) and apk_candidate.is_file():
                file_size = apk_candidate.stat().st_size
                self.send_response(200)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Disposition", 'attachment; filename="AccessPath_IIT_ISM_Dhanbad.apk"')
                self.send_header("Content-Length", str(file_size))
                self.end_headers()
                with open(apk_candidate, "rb") as f:
                    while chunk := f.read(65536):
                        self.wfile.write(chunk)
                return
            self._send_json_response(404, {"error": "APK file not found on server"})
            return

        # Health check
        if req_path in ["/", "/api/health"]:
            self._send_json_response(200, {
                "status": "healthy",
                "campus": "IIT (ISM) Dhanbad",
                "service": "AccessPath Sync Engine v1.1",
                "timestamp": str(os.path.getmtime(DATA_FILE)) if os.path.exists(DATA_FILE) else None,
            })
            return

        # Places & Reviews sync (public read)
        if req_path == "/api/places":
            with _DATA_LOCK:
                places = load_data(DATA_FILE, [])
            self._send_json_response(200, {
                "status": "success",
                "count": len(places),
                "places": places,
            })
            return

        # Users list (admin-only, PII protected)
        if req_path == "/api/users":
            if not self._require_admin_auth():
                return
            with _DATA_LOCK:
                users = load_data(USERS_FILE, [])
            sanitized = [
                {k: v for k, v in u.items() if k not in ("password", "passwordHash", "pin")}
                for u in users
                if isinstance(u, dict)
            ]
            self._send_json_response(200, {
                "status": "success",
                "count": len(sanitized),
                "users": sanitized,
            })
            return

        # Notifications list (authenticated; filtered specifically by user)
        if req_path == "/api/notifications":
            if not self._require_client_auth():
                return
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            user_param = qs.get("user", [None])[0]
            if not user_param and not _is_valid_admin(self.headers):
                self._send_json_response(400, {"error": "Missing user query parameter"})
                return

            with _DATA_LOCK:
                all_notifs = load_data(NOTIFICATIONS_FILE, [])
            if user_param:
                u_clean = user_param.strip().lower()
                user_notifs = [
                    n for n in all_notifs
                    if n.get("targetUser", "").strip().lower() in (u_clean, "all")
                    or n.get("targetUserId", "").strip().lower() == u_clean
                ]
            else:
                user_notifs = all_notifs
            self._send_json_response(200, {
                "status": "success",
                "count": len(user_notifs),
                "notifications": user_notifs,
            })
            return

        # Hazards & Animal Detection beacons (public read)
        if req_path == "/api/hazards":
            with _DATA_LOCK:
                hazards = load_data(HAZARDS_FILE, [])
            self._send_json_response(200, {
                "status": "success",
                "count": len(hazards),
                "hazards": hazards,
            })
            return

        self._send_json_response(404, {"error": "Endpoint not found"})

    def do_POST(self):
        if not self._enforce_rate_limit():
            return
        req_path = self._req_path()

        try:
            # Replace or seed entire places collection
            if req_path == "/api/places/sync":
                if not self._require_client_auth():
                    return
                payload = self._read_json_body()
                incoming = payload.get("places")
                if not isinstance(incoming, list):
                    self._send_json_response(400, {"error": "'places' must be a list"})
                    return
                for item in incoming:
                    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                        self._send_json_response(400, {"error": "Every place item must be an object with a non-empty string 'id'"})
                        return

                is_admin = _is_valid_admin(self.headers)
                with _DATA_LOCK:
                    existing = load_data(DATA_FILE, [])
                    if not existing:
                        save_data(DATA_FILE, incoming)
                        merged = incoming
                    else:
                        places_map = {p["id"]: p for p in existing if isinstance(p, dict) and "id" in p}
                        for p in incoming:
                            pid = p["id"]
                            if pid in places_map:
                                seen_users = {f"{r.get('u')}_{r.get('t')}" for r in places_map[pid].get("rv", [])}
                                for r in p.get("rv", []):
                                    if not isinstance(r, dict):
                                        continue
                                    key = f"{r.get('u')}_{r.get('t')}"
                                    if key not in seen_users:
                                        places_map[pid].setdefault("rv", []).append(r)
                                        seen_users.add(key)
                                if is_admin:
                                    if "lo" in p:
                                        places_map[pid]["lo"] = bool(p["lo"])
                                    if "an" in p:
                                        places_map[pid]["an"] = p["an"]
                            else:
                                places_map[pid] = p
                        merged = list(places_map.values())
                        save_data(DATA_FILE, merged)

                self._send_json_response(200, {
                    "status": "synchronized",
                    "count": len(merged),
                    "places": merged,
                })
                return

            # Add single review to place
            if req_path == "/api/reviews":
                if not self._require_client_auth():
                    return
                payload = self._read_json_body()
                place_id = payload.get("placeId")
                review = payload.get("review")

                if not isinstance(place_id, str) or not place_id.strip() or not isinstance(review, dict):
                    self._send_json_response(400, {"error": "Missing or invalid placeId or review"})
                    return

                with _DATA_LOCK:
                    places = load_data(DATA_FILE, [])
                    found = False
                    for p in places:
                        if p.get("id") == place_id:
                            p.setdefault("rv", []).append(review)
                            found = True
                            break
                    if found:
                        save_data(DATA_FILE, places)

                if found:
                    self._send_json_response(200, {"status": "review_added", "placeId": place_id})
                else:
                    self._send_json_response(404, {"error": f"Place {place_id} not found"})
                return

            # Upvote / Like Review with targeted notification specifically to author
            if req_path == "/api/reviews/like":
                if not self._require_client_auth():
                    return
                payload = self._read_json_body()
                place_id = payload.get("placeId")
                review_user = payload.get("reviewUser")
                liked_by = str(payload.get("likedBy", "A fellow student"))
                place_name = str(payload.get("placeName", "Campus Venue"))

                if not isinstance(place_id, str) or not place_id.strip():
                    self._send_json_response(400, {"error": "Missing or invalid placeId"})
                    return

                notif = None
                with _DATA_LOCK:
                    places = load_data(DATA_FILE, [])
                    found = False
                    for p in places:
                        if p.get("id") == place_id:
                            for r in p.get("rv", []):
                                if r.get("u") == review_user:
                                    r["up"] = r.get("up", 0) + 1
                                    found = True
                                    break
                            if found:
                                break
                    if found:
                        save_data(DATA_FILE, places)

                    if isinstance(review_user, str) and review_user.strip() and review_user.lower() != liked_by.lower():
                        notifications = load_data(NOTIFICATIONS_FILE, [])
                        notif = {
                            "id": f"notif_{int(time.time() * 1000)}",
                            "targetUser": review_user,
                            "fromUser": liked_by,
                            "title": "Review Upvoted! 👍",
                            "message": f"{liked_by} liked your accessibility feedback on {place_name}!",
                            "placeId": place_id,
                            "time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "isRead": False,
                        }
                        notifications.insert(0, notif)
                        save_data(NOTIFICATIONS_FILE, notifications)

                self._send_json_response(200, {
                    "status": "liked",
                    "placeId": place_id,
                    "notificationCreated": notif is not None,
                    "notification": notif,
                })
                return

            # Mark Notification(s) as Read (require explicit non-empty user)
            if req_path == "/api/notifications/read":
                if not self._require_client_auth():
                    return
                payload = self._read_json_body()
                user = str(payload.get("user", "")).strip().lower()
                if not user:
                    self._send_json_response(400, {"error": "Missing required 'user' field"})
                    return
                notif_id = payload.get("id")
                with _DATA_LOCK:
                    notifications = load_data(NOTIFICATIONS_FILE, [])
                    for n in notifications:
                        if n.get("targetUser", "").strip().lower() == user:
                            if not notif_id or notif_id == "all" or n.get("id") == notif_id:
                                n["isRead"] = True
                    save_data(NOTIFICATIONS_FILE, notifications)
                self._send_json_response(200, {"status": "success", "message": "Marked read"})
                return

            # Add new custom place
            if req_path == "/api/places":
                if not self._require_client_auth():
                    return
                new_place = self._read_json_body()
                if not isinstance(new_place.get("id"), str) or not new_place["id"].strip():
                    self._send_json_response(400, {"error": "Place must include a non-empty string 'id'"})
                    return
                if not isinstance(new_place.get("n"), str) or not new_place["n"].strip():
                    self._send_json_response(400, {"error": "Place must include a non-empty string name 'n'"})
                    return
                with _DATA_LOCK:
                    places = load_data(DATA_FILE, [])
                    places = [p for p in places if p.get("id") != new_place["id"]]
                    places.append(new_place)
                    save_data(DATA_FILE, places)
                self._send_json_response(201, {"status": "place_created", "place": new_place})
                return

            # Admin: Update lift status
            if req_path == "/api/admin/lift":
                if not self._require_admin_auth():
                    return
                payload = self._read_json_body()
                place_id = payload.get("placeId")
                is_operational = payload.get("isLiftOperational")
                if not isinstance(place_id, str) or not place_id.strip() or not isinstance(is_operational, bool):
                    self._send_json_response(400, {"error": "placeId (str) and isLiftOperational (bool) are required"})
                    return

                with _DATA_LOCK:
                    places = load_data(DATA_FILE, [])
                    found = False
                    for p in places:
                        if p.get("id") == place_id:
                            p["lo"] = is_operational
                            found = True
                            break
                    if found:
                        save_data(DATA_FILE, places)
                if not found:
                    self._send_json_response(404, {"error": f"Place {place_id} not found"})
                    return
                self._send_json_response(200, {
                    "status": "lift_status_updated",
                    "placeId": place_id,
                    "isOperational": is_operational,
                })
                return

            # Admin: Update campus advisory / notice
            if req_path == "/api/admin/notice":
                if not self._require_admin_auth():
                    return
                payload = self._read_json_body()
                place_id = payload.get("placeId")
                notice = payload.get("adminNotice")
                if not isinstance(place_id, str) or not place_id.strip():
                    self._send_json_response(400, {"error": "placeId (str) is required"})
                    return
                if notice is not None and not isinstance(notice, str):
                    self._send_json_response(400, {"error": "adminNotice must be a string or null"})
                    return

                with _DATA_LOCK:
                    places = load_data(DATA_FILE, [])
                    found = False
                    for p in places:
                        if p.get("id") == place_id:
                            p["an"] = notice
                            found = True
                            break
                    if found:
                        save_data(DATA_FILE, places)
                if not found:
                    self._send_json_response(404, {"error": f"Place {place_id} not found"})
                    return
                self._send_json_response(200, {
                    "status": "notice_updated",
                    "placeId": place_id,
                    "adminNotice": notice,
                })
                return

            # User register / record
            if req_path == "/api/users":
                if not self._require_client_auth():
                    return
                user = self._read_json_body()
                if not isinstance(user.get("id"), str) or not user["id"].strip():
                    self._send_json_response(400, {"error": "User must include a non-empty string 'id'"})
                    return
                safe_user = {k: v for k, v in user.items() if k not in ("password", "passwordHash", "pin")}
                if not _is_valid_admin(self.headers):
                    safe_user["ro"] = "student"
                with _DATA_LOCK:
                    users = load_data(USERS_FILE, [])
                    users = [u for u in users if u.get("id") != safe_user["id"]]
                    users.append(safe_user)
                    save_data(USERS_FILE, users)
                self._send_json_response(200, {"status": "user_saved", "user": safe_user})
                return

            # Broadcast safety hazard beacon (animal or obstacle)
            if req_path == "/api/hazards":
                if not self._require_client_auth():
                    return
                hazard = self._read_json_body()
                if not isinstance(hazard.get("id"), str) or not hazard["id"].strip():
                    self._send_json_response(400, {"error": "Hazard must include a non-empty string 'id'"})
                    return
                with _DATA_LOCK:
                    hazards = load_data(HAZARDS_FILE, [])
                    hazards = [h for h in hazards if h.get("id") != hazard["id"]]
                    hazards.insert(0, hazard)
                    hazards = hazards[:50]
                    save_data(HAZARDS_FILE, hazards)

                    notifs = load_data(NOTIFICATIONS_FILE, [])
                    threat_icon = (
                        "🐕" if hazard.get("threatClass") == "dog"
                        else ("🐒" if hazard.get("threatClass") == "monkey"
                        else ("🐂" if hazard.get("threatClass") == "cattle" else "⚠️"))
                    )
                    new_notif = {
                        "id": f"notif_hazard_{int(time.time() * 1000)}",
                        "targetUser": "all",
                        "fromUser": hazard.get("reportedBy", "Campus Safety Patrol"),
                        "title": f"{threat_icon} Safety Alert: {hazard.get('title')}",
                        "message": f"{hazard.get('description', 'Detected on campus path.')} Pinned on Map.",
                        "placeId": hazard.get("id"),
                        "time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "isRead": False,
                    }
                    notifs.insert(0, new_notif)
                    save_data(NOTIFICATIONS_FILE, notifs[:100])

                self._send_json_response(201, {
                    "status": "hazard_broadcasted",
                    "hazard": hazard,
                })
                return

            self._send_json_response(404, {"error": "Endpoint not found"})
        except _PayloadError as e:
            self._send_json_response(e.status_code, {"error": e.message})


def run_server():
    server_address = (HOST, PORT)
    httpd = ThreadingHTTPServer(server_address, SyncHandler)
    print(f"AccessPath Sync Engine running on http://{HOST}:{PORT}")
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down backend server.")
        httpd.server_close()


if __name__ == "__main__":
    run_server()
