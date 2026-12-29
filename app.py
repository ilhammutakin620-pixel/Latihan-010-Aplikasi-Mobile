"""
Notification API + Web Admin — Materi 8 & 9
=============================================
Satu aplikasi Flask yang melayani DUA client:
  • Web Admin (browser)  → halaman  /, /users, /devices, /history, /runs
                           data via /api/...    (header X-API-Key)
  • Aplikasi Flutter     → data via /api/me/... (header Authorization: Bearer <Firebase ID Token>)
                           termasuk chat: /api/me/chats/... ([Materi 10])
                           dan lari: /api/me/runs/... ([Materi 12])

Persiapan:
  1. Jalankan MySQL (Laragon) lalu import schema.sql (dan seed.sql jika mau data contoh),
     lalu schema_chat.sql untuk fitur chat (Materi 10)
     dan schema_lari.sql untuk pelacak lari (Materi 12)
  2. Salin .env.example menjadi .env, isi ADMIN_API_KEY
  3. pip install -r requirements.txt
Jalankan:
  python app.py      → buka http://localhost:5000
"""
import json
import os
import socket
from datetime import date, datetime
from decimal import Decimal

from flask import Flask, request, send_from_directory
from flask.json.provider import DefaultJSONProvider
from flask_sock import Sock
from pymysql.err import OperationalError
from werkzeug.exceptions import HTTPException

from auth import verify_firebase_token_string
from config import Config
from db import close_db, execute, query_one
from responses import error, ok
from routes import admin_api, chat_api, mobile_api, run_api, web
from ws_hub import dumps_event, ws_hub


class JSONProvider(DefaultJSONProvider):
    """Tanggal dikirim dalam format ISO 8601 (2026-11-30T09:15:00),
    format yang mudah dibaca DateTime.parse() di Dart/Flutter."""

    def default(self, o):
        if isinstance(o, (datetime, date)):
            return o.isoformat()
        if isinstance(o, Decimal):
            return int(o) if o == o.to_integral_value() else float(o)
        return super().default(o)


app = Flask(__name__)
app.json = JSONProvider(app)
app.json.ensure_ascii = False
app.teardown_appcontext(close_db)
sock = Sock(app)

app.register_blueprint(mobile_api.bp)
app.register_blueprint(chat_api.bp)  # [Materi 10] chat
app.register_blueprint(run_api.bp)  # [Materi 12] pelacak lari (aplikasi)
app.register_blueprint(run_api.admin_bp)  # [Materi 12] riwayat lari (web admin)
app.register_blueprint(admin_api.bp)
app.register_blueprint(web.bp)


@app.get("/uploads/chat/<path:filename>")
def serve_chat_upload(filename):
    """Menyajikan gambar chat yang diunggah (Latihan E)."""
    chat_api.CHAT_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return send_from_directory(chat_api.CHAT_UPLOAD_DIR, filename)


@sock.route("/ws/chats/<int:chat_id>")
def chat_websocket(ws, chat_id):
    """WebSocket dua arah per ruang chat (Latihan F, flask-sock)."""
    header = request.headers.get("Authorization", "")
    token = header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else ""
    if not token:
        token = request.args.get("token", "").strip()
    if not token:
        ws.send(dumps_event({"type": "error", "message": "Token Firebase wajib dikirim"}))
        return

    try:
        claims = verify_firebase_token_string(token)
    except Exception as e:
        ws.send(dumps_event({"type": "error", "message": f"Token tidak valid: {e}"}))
        return

    user = query_one("SELECT * FROM users WHERE firebase_uid = %s", (claims["sub"],))
    if user is None or not user["is_active"]:
        ws.send(dumps_event({"type": "error", "message": "User tidak terdaftar atau nonaktif"}))
        return

    member = query_one(
        "SELECT id FROM conversation_members WHERE conversation_id = %s AND user_id = %s",
        (chat_id, user["id"]),
    )
    if member is None:
        ws.send(dumps_event({"type": "error", "message": "Chat tidak ditemukan"}))
        return

    user_id = user["id"]
    sender_name = user.get("name") or user.get("email") or "User"
    execute("UPDATE users SET last_seen_at = NOW() WHERE id = %s", (user_id,))
    close_db()
    ws_hub.join(chat_id, user_id, ws)
    try:
        ws.send(dumps_event({"type": "connected", "chat_id": chat_id}))
        while True:
            raw = ws.receive(timeout=25)
            if raw is None:
                # Keepalive ping untuk mencegah proxy/Ngrok memutus koneksi idle
                ws.send(dumps_event({"type": "ping"}))
                execute("UPDATE users SET last_seen_at = NOW() WHERE id = %s", (user_id,))
                close_db()
                continue
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                continue
            event_type = payload.get("type")
            if event_type == "ping":
                ws.send(dumps_event({"type": "pong"}))
            elif event_type == "typing":
                chat_api._record_typing(chat_id, user_id)
                ws_hub.broadcast(
                    chat_id,
                    {
                        "type": "typing",
                        "chat_id": chat_id,
                        "user_id": user_id,
                        "sender_name": sender_name,
                    },
                    exclude_user_id=user_id,
                )
    except Exception:
        pass
    finally:
        ws_hub.leave(chat_id, user_id, ws)


@app.get("/api/health")
def health():
    """Endpoint paling sederhana untuk cek apakah server hidup (tanpa auth)."""
    return ok({"status": "up", "server_time": datetime.now()}, "Server berjalan")


# ------------------------------------------------------------------
# Error handler: request ke /api/... SELALU dibalas JSON, bukan HTML
# ------------------------------------------------------------------
HTTP_MESSAGES = {
    400: "Request tidak valid",
    404: "Endpoint tidak ditemukan. Periksa URL-nya.",
    405: "Method HTTP tidak diizinkan untuk endpoint ini",
}


@app.errorhandler(HTTPException)
def handle_http_error(e: HTTPException):
    if request.path.startswith("/api/"):
        return error(HTTP_MESSAGES.get(e.code, e.name), e.code)
    return e


@app.errorhandler(OperationalError)
def handle_db_error(e: OperationalError):
    return error(f"Gagal terhubung ke database MySQL: {e.args[-1]}", 503)


@app.errorhandler(Exception)
def handle_unexpected(e: Exception):
    app.logger.exception(e)
    if request.path.startswith("/api/"):
        return error(f"Terjadi kesalahan di server: {e}", 500)
    return "Terjadi kesalahan di server. Lihat log di terminal.", 500


def _local_ip() -> str:
    """Cari IP laptop di jaringan WiFi (untuk diakses dari HP)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


if __name__ == "__main__":
    # Di dalam Docker, IP yang terdeteksi adalah IP container (172.x),
    # bukan IP laptop — jadi tampilkan petunjuk saja.
    in_docker = os.path.exists("/.dockerenv")
    lan_ip = "IP-LAPTOP (cek: ipconfig)" if in_docker else _local_ip()
    print("=" * 60)
    print(" Notification API + Web Admin" + ("  [Docker]" if in_docker else ""))
    print(f"  Web admin      : http://localhost:{Config.PORT}")
    print(f"  Dari emulator  : http://10.0.2.2:{Config.PORT}/api")
    print(f"  Dari HP (WiFi) : http://{lan_ip}:{Config.PORT}/api")
    print("=" * 60)
    app.run(host=Config.HOST, port=Config.PORT, debug=True)
