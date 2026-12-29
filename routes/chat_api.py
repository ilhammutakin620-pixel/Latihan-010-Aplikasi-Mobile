"""[Materi 10] API CHAT untuk aplikasi Flutter (seperti WhatsApp).

Semua endpoint wajib header:  Authorization: Bearer <Firebase ID Token>

| Method | Endpoint                            | Fungsi                               |
|--------|-------------------------------------|--------------------------------------|
| GET    | /api/me/contacts?search=            | daftar user yang bisa diajak chat    |
| GET    | /api/me/chats                       | daftar percakapan saya (+ belum baca)|
| POST   | /api/me/chats                       | buka / buat chat private             |
| POST   | /api/me/groups                      | buat grup chat baru (Latihan D)      |
| GET    | /api/me/chats/<id>/messages         | ambil pesan (?after_id= / ?before_id=)|
| POST   | /api/me/chats/<id>/messages         | kirim pesan teks / image_url         |
| POST   | /api/me/chats/<id>/images           | upload & kirim gambar (Latihan E)    |
| PATCH  | /api/me/chats/<id>/read             | tandai sudah dibaca (centang biru)   |
| DELETE | /api/me/chats/<id>/messages/<msgId> | hapus pesan milik sendiri (<= 1 jam) |
| POST   | /api/me/chats/<id>/typing           | kirim indikator sedang mengetik      |

Cara kerja "real-time":
  1. Pesan disimpan ke MySQL (sumber kebenaran).
  2. Server mengirim push FCM ke HP penerima → aplikasi langsung mengambil pesan baru.
  3. Aplikasi juga mengecek berkala (polling) sebagai cadangan jika push terlambat.

Status "Online": setiap request aplikasi memperbarui users.last_seen_at
(lihat touch_last_seen). Online = aktif dalam ONLINE_SECONDS terakhir.
"""
from datetime import datetime
from pathlib import Path
import time
import uuid

from flask import Blueprint, g, request
from pymysql.err import IntegrityError

from auth import require_firebase_user
from config import BASE_DIR
from db import execute, query_all, query_one
from push import push_to_users
from responses import error, ok
from ws_hub import ws_hub

bp = Blueprint("chat_api", __name__, url_prefix="/api/me")

MAX_BODY = 2000        # panjang maksimal satu pesan
DEFAULT_LIMIT = 30     # jumlah pesan per halaman
CONTACT_FIELDS = "id, name, email, nim, prodi, role, photo_url"
ONLINE_SECONDS = 60    # dianggap "Online" jika aktif dalam 60 detik terakhir
TOUCH_SECONDS = 30     # last_seen_at diperbarui paling sering 1x per 30 detik
DELETE_WINDOW_SECONDS = 3600
DELETED_MESSAGE_TEXT = "Pesan ini telah dihapus"
TYPING_TTL_SECONDS = 4.0
MAX_GROUP_TITLE = 100
MAX_IMAGE_BYTES = 5 * 1024 * 1024
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
CHAT_UPLOAD_DIR = BASE_DIR / "uploads" / "chat"

# Status mengetik sementara di memori per (chat_id, user_id) -> monotonic timestamp
_typing_state: dict[tuple[int, int], float] = {}


def _record_typing(chat_id: int, user_id: int) -> None:
    _typing_state[(chat_id, user_id)] = time.monotonic()


def _clear_typing(chat_id: int, user_id: int) -> None:
    _typing_state.pop((chat_id, user_id), None)


def _is_peer_typing(chat_id: int, my_user_id: int) -> bool:
    now = time.monotonic()
    stale = [k for k, ts in _typing_state.items() if now - ts > TYPING_TTL_SECONDS]
    for k in stale:
        _typing_state.pop(k, None)
    return any(cid == chat_id and uid != my_user_id for cid, uid in _typing_state)


def _presence(alias: str = "") -> str:
    """Kolom status online. Dihitung di MySQL (jam server), bukan di HP,
    karena jam HP bisa berbeda dengan jam server."""
    a = f"{alias}." if alias else ""
    return (
        f"{a}last_seen_at, ({a}last_seen_at IS NOT NULL AND "
        f"{a}last_seen_at >= NOW() - INTERVAL {ONLINE_SECONDS} SECOND) AS is_online"
    )


# =====================================================================
# Status online: dicatat otomatis setelah SETIAP request aplikasi
# =====================================================================
@bp.after_app_request
def touch_last_seen(response):
    """Berlaku untuk semua endpoint yang memakai @require_firebase_user (g.user terisi),
    termasuk /api/me/... dari materi 9 — jadi file auth.py tidak perlu diubah."""
    user = g.get("user")
    if user and response.status_code < 400:
        last = user.get("last_seen_at")
        if last is None or (datetime.now() - last).total_seconds() > TOUCH_SECONDS:
            try:
                execute("UPDATE users SET last_seen_at = NOW() WHERE id = %s", (user["id"],))
            except Exception as e:  # kolom belum ada (schema_chat.sql bagian 4 belum dijalankan)
                print(f"[CHAT] Gagal memperbarui last_seen_at: {e}")
    return response


# =====================================================================
# Fungsi bantu
# =====================================================================
def _need_login_first():
    return error("User belum terdaftar. Panggil POST /api/me/login terlebih dahulu.", 404)


def _membership(chat_id: int) -> dict | None:
    """Baris conversation_members milik user yang login (None = bukan anggota)."""
    return query_one(
        "SELECT * FROM conversation_members WHERE conversation_id = %s AND user_id = %s",
        (chat_id, g.user["id"]),
    )


def _others_progress(chat_id: int) -> tuple[int, int]:
    """Sampai pesan mana SEMUA anggota lain sudah menerima & membaca.
    Untuk chat private hanya ada 1 anggota lain. Untuk grup dipakai MIN
    (centang biru jika semua anggota sudah membaca)."""
    row = query_one(
        "SELECT MIN(last_delivered_message_id) AS delivered, MIN(last_read_message_id) AS read_id "
        "FROM conversation_members WHERE conversation_id = %s AND user_id <> %s",
        (chat_id, g.user["id"]),
    )
    return int(row["delivered"] or 0), int(row["read_id"] or 0)


def _mark_delivered(chat_ids: list[int] | None = None):
    """Saat aplikasi mengambil data, berarti pesan sudah SAMPAI di HP → centang dua."""
    sql = (
        "UPDATE conversation_members cm SET cm.last_delivered_message_id = GREATEST("
        "  cm.last_delivered_message_id,"
        "  (SELECT COALESCE(MAX(m.id), 0) FROM messages m WHERE m.conversation_id = cm.conversation_id)"
        ") WHERE cm.user_id = %s"
    )
    params = [g.user["id"]]
    if chat_ids:
        sql += f" AND cm.conversation_id IN ({', '.join(['%s'] * len(chat_ids))})"
        params += chat_ids
    execute(sql, params)


def _clean_person(row: dict, with_phone: bool = False) -> dict:
    """Data user untuk aplikasi chat (+ status online)."""
    keys = ["id", "name", "email", "nim", "prodi", "role", "photo_url", "last_seen_at"]
    if with_phone:
        keys.append("phone")  # hanya untuk lawan bicara, tidak di daftar kontak
    person = {k: row.get(k) for k in keys}
    person["is_online"] = bool(row.get("is_online"))
    return person


def _peer_of(chat_id: int) -> dict | None:
    """Lawan bicara di chat PRIVATE (None untuk grup)."""
    row = query_one(
        f"SELECT u.{CONTACT_FIELDS.replace(', ', ', u.')}, u.phone, {_presence('u')} "
        "FROM conversation_members cm JOIN users u ON u.id = cm.user_id "
        "JOIN conversations c ON c.id = cm.conversation_id "
        "WHERE cm.conversation_id = %s AND cm.user_id <> %s AND c.type = 'private'",
        (chat_id, g.user["id"]),
    )
    return _clean_person(row, with_phone=True) if row else None


def _is_valid_image_bytes(header: bytes) -> bool:
    if header.startswith(b"\xff\xd8\xff"):
        return True  # JPEG
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return True  # PNG
    if header.startswith((b"GIF87a", b"GIF89a")):
        return True  # GIF
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return True  # WEBP
    return False


def _save_uploaded_image(file_storage) -> tuple[str | None, str | None]:
    """Validasi dan simpan gambar ke uploads/chat/. Mengembalikan (url, error_msg)."""
    if file_storage is None or not (file_storage.filename or "").strip():
        return None, "File gambar wajib diunggah (field: image)"
    ext = Path(file_storage.filename).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        return None, "Format gambar harus JPG, PNG, GIF, atau WEBP"

    raw = file_storage.read(MAX_IMAGE_BYTES + 1)
    if not raw:
        return None, "File gambar kosong"
    if len(raw) > MAX_IMAGE_BYTES:
        return None, "Ukuran gambar maksimal 5 MB"
    if not _is_valid_image_bytes(raw[:16]):
        return None, "Isi file bukan gambar yang valid"

    CHAT_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex}{ext}"
    (CHAT_UPLOAD_DIR / filename).write_bytes(raw)
    return f"/uploads/chat/{filename}", None


def _chat_members(chat_id: int) -> list[dict]:
    """Semua anggota percakapan beserta status online."""
    rows = query_all(
        f"SELECT u.{CONTACT_FIELDS.replace(', ', ', u.')}, {_presence('u')} "
        "FROM conversation_members cm JOIN users u ON u.id = cm.user_id "
        "WHERE cm.conversation_id = %s ORDER BY COALESCE(u.name, u.email)",
        (chat_id,),
    )
    return [_clean_person(r) for r in rows]


def _clean_message(row: dict) -> dict:
    deleted_at = row.get("deleted_at")
    is_deleted = deleted_at is not None
    return {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "sender_id": row["sender_id"],
        "sender_name": row.get("sender_name"),
        "body": DELETED_MESSAGE_TEXT if is_deleted else row["body"],
        "image_url": None if is_deleted else row.get("image_url"),
        "client_id": row["client_id"],
        "created_at": row["created_at"],
        "deleted_at": deleted_at,
        "is_deleted": is_deleted,
        "is_mine": row["sender_id"] == g.user["id"],
    }


MESSAGE_SELECT = (
    "SELECT m.id, m.conversation_id, m.sender_id, m.body, m.image_url, "
    "m.client_id, m.created_at, m.deleted_at, "
    "COALESCE(u.name, u.email) AS sender_name "
    "FROM messages m JOIN users u ON u.id = m.sender_id "
)


def _load_chats(chat_id: int | None = None, only_with_messages: bool = True) -> list[dict]:
    """Daftar percakapan user yang login, lengkap dengan lawan bicara,
    pesan terakhir, jumlah belum dibaca, dan progres baca anggota lain."""
    where = "me.user_id = %s"
    params: list = [g.user["id"]]
    if chat_id is not None:
        where += " AND c.id = %s"
        params.append(chat_id)
    if only_with_messages:
        where += " AND (m.id IS NOT NULL OR c.type = 'group')"

    rows = query_all(
        "SELECT c.id, c.type, c.title, c.created_at, "
        "  m.id AS last_id, m.sender_id AS last_sender_id, m.body AS last_body, "
        "  m.image_url AS last_image_url, m.client_id AS last_client_id, "
        "  m.created_at AS last_created_at, m.deleted_at AS last_deleted_at, "
        "  (SELECT COUNT(*) FROM messages x WHERE x.conversation_id = c.id "
        "     AND x.id > me.last_read_message_id AND x.sender_id <> me.user_id) AS unread_count "
        "FROM conversation_members me "
        "JOIN conversations c ON c.id = me.conversation_id "
        "LEFT JOIN messages m ON m.id = (SELECT MAX(id) FROM messages WHERE conversation_id = c.id) "
        f"WHERE {where} "
        "ORDER BY COALESCE(m.created_at, c.created_at) DESC, c.id DESC",
        params,
    )
    if not rows:
        return []

    # Anggota LAIN dari semua percakapan di atas — cukup satu query
    ids = [r["id"] for r in rows]
    members = query_all(
        "SELECT cm.conversation_id, cm.last_delivered_message_id, cm.last_read_message_id, "
        f"  u.{CONTACT_FIELDS.replace(', ', ', u.')}, u.phone, {_presence('u')} "
        "FROM conversation_members cm JOIN users u ON u.id = cm.user_id "
        f"WHERE cm.conversation_id IN ({', '.join(['%s'] * len(ids))}) AND cm.user_id <> %s",
        [*ids, g.user["id"]],
    )
    by_chat: dict[int, list[dict]] = {}
    for mem in members:
        by_chat.setdefault(mem["conversation_id"], []).append(mem)

    result = []
    for r in rows:
        others = by_chat.get(r["id"], [])
        peer = None
        if r["type"] == "private" and others:
            peer = _clean_person(others[0], with_phone=True)
        title = r["title"] or (peer and (peer["name"] or peer["email"])) or "Chat"
        last_message = None
        if r["last_id"]:
            last_deleted = r.get("last_deleted_at") is not None
            last_message = {
                "id": r["last_id"],
                "conversation_id": r["id"],
                "sender_id": r["last_sender_id"],
                "body": DELETED_MESSAGE_TEXT if last_deleted else r["last_body"],
                "image_url": None if last_deleted else r.get("last_image_url"),
                "client_id": r["last_client_id"],
                "created_at": r["last_created_at"],
                "deleted_at": r.get("last_deleted_at"),
                "is_deleted": last_deleted,
                "is_mine": r["last_sender_id"] == g.user["id"],
            }
        result.append({
            "id": r["id"],
            "type": r["type"],
            "title": title,
            "peer": peer,
            "member_count": len(others) + 1,
            "last_message": last_message,
            "unread_count": int(r["unread_count"]),
            "delivered_up_to": min((o["last_delivered_message_id"] for o in others), default=0),
            "read_up_to": min((o["last_read_message_id"] for o in others), default=0),
        })
    return result


# =====================================================================
# 1. KONTAK
# =====================================================================
@bp.get("/contacts")
@require_firebase_user
def contacts():
    """Semua user aktif selain diri sendiri. ?search= mencari nama / email / NIM."""
    if g.user is None:
        return _need_login_first()
    search = request.args.get("search", "").strip()
    sql = f"SELECT {CONTACT_FIELDS}, {_presence()} FROM users WHERE is_active = 1 AND id <> %s"
    params: list = [g.user["id"]]
    if search:
        sql += " AND (name LIKE %s OR email LIKE %s OR nim LIKE %s)"
        like = f"%{search}%"
        params += [like, like, like]
    sql += " ORDER BY COALESCE(name, email) LIMIT 50"
    return ok([_clean_person(r) for r in query_all(sql, params)])


# =====================================================================
# 2. DAFTAR PERCAKAPAN
# =====================================================================
@bp.get("/chats")
@require_firebase_user
def list_chats():
    if g.user is None:
        return _need_login_first()
    _mark_delivered()  # semua pesan yang terlihat di daftar → sudah sampai
    chats = _load_chats()
    total_unread = sum(c["unread_count"] for c in chats)
    return ok(chats, total_unread=total_unread)


@bp.post("/chats")
@require_firebase_user
def open_chat():
    """Body: {"user_id": 7}. Membuka chat private dengan user 7.
    Jika sudah pernah ada → 200 (chat lama), jika belum → 201 (chat baru)."""
    if g.user is None:
        return _need_login_first()
    body = request.get_json(silent=True) or {}
    other_id = body.get("user_id")
    if not isinstance(other_id, int) or isinstance(other_id, bool):
        return error("Data tidak valid", 422, {"user_id": "Wajib angka (id user)"})
    if other_id == g.user["id"]:
        return error("Data tidak valid", 422, {"user_id": "Tidak bisa chat dengan diri sendiri"})
    other = query_one("SELECT id FROM users WHERE id = %s AND is_active = 1", (other_id,))
    if other is None:
        return error("User tujuan tidak ditemukan", 404)

    a, b = sorted([g.user["id"], other_id])
    key = f"{a}-{b}"
    existing = query_one("SELECT id FROM conversations WHERE private_key = %s", (key,))
    status, message = 200, "Chat sudah ada"
    if existing:
        chat_id = existing["id"]
    else:
        try:
            chat_id = execute(
                "INSERT INTO conversations (type, private_key, created_by) VALUES ('private', %s, %s)",
                (key, g.user["id"]),
            )
            execute(
                "INSERT INTO conversation_members (conversation_id, user_id) VALUES (%s, %s), (%s, %s)",
                (chat_id, a, chat_id, b),
            )
            status, message = 201, "Chat baru dibuat"
        except IntegrityError:
            # Dua orang membuka chat bersamaan → pakai yang sudah dibuat duluan
            chat_id = query_one("SELECT id FROM conversations WHERE private_key = %s", (key,))["id"]

    chat = _load_chats(chat_id, only_with_messages=False)[0]
    return ok(chat, message, status)


@bp.post("/groups")
@require_firebase_user
def create_group():
    """Body: {"title": "Kelas Mobile A", "user_ids": [2, 3, 5]} (Latihan D)."""
    if g.user is None:
        return _need_login_first()
    body = request.get_json(silent=True) or {}
    title = str(body.get("title", "")).strip()
    raw_ids = body.get("user_ids")

    errors: dict[str, str] = {}
    if not title:
        errors["title"] = "Nama grup wajib diisi"
    elif len(title) > MAX_GROUP_TITLE:
        errors["title"] = f"Nama grup maksimal {MAX_GROUP_TITLE} karakter"

    if not isinstance(raw_ids, list) or not raw_ids:
        errors["user_ids"] = "Pilih minimal satu anggota grup"
    else:
        if any(not isinstance(uid, int) or isinstance(uid, bool) for uid in raw_ids):
            errors["user_ids"] = "Semua user_ids wajib berupa angka id user"
    if errors:
        return error("Data tidak valid", 422, errors)

    member_ids = sorted({uid for uid in raw_ids if uid != g.user["id"]})
    if not member_ids:
        return error("Data tidak valid", 422, {"user_ids": "Pilih minimal satu user lain"})

    placeholders = ", ".join(["%s"] * len(member_ids))
    valid_rows = query_all(
        f"SELECT id FROM users WHERE is_active = 1 AND id IN ({placeholders})",
        member_ids,
    )
    valid_ids = {r["id"] for r in valid_rows}
    if len(valid_ids) != len(member_ids):
        return error("Sebagian user anggota tidak ditemukan atau tidak aktif", 404)

    chat_id = execute(
        "INSERT INTO conversations (type, title, private_key, created_by) VALUES ('group', %s, NULL, %s)",
        (title, g.user["id"]),
    )
    all_members = [g.user["id"], *member_ids]
    values_sql = ", ".join(["(%s, %s)"] * len(all_members))
    params: list = []
    for uid in all_members:
        params += [chat_id, uid]
    execute(
        f"INSERT INTO conversation_members (conversation_id, user_id) VALUES {values_sql}",
        params,
    )

    chat = _load_chats(chat_id, only_with_messages=False)[0]
    return ok(chat, "Grup baru dibuat", 201)


# =====================================================================
# 3. PESAN
# =====================================================================
@bp.get("/chats/<int:chat_id>/messages")
@require_firebase_user
def get_messages(chat_id):
    """Query parameter (pilih salah satu):
      (kosong)      → pesan TERBARU (saat ruang chat dibuka)
      ?after_id=120 → pesan SETELAH id 120 (pesan baru, dipakai polling)
      ?before_id=80 → pesan SEBELUM id 80 (scroll ke atas, pesan lama)
      ?limit=30     → jumlah maksimal (default 30, maks 100)
    """
    if g.user is None:
        return _need_login_first()
    if _membership(chat_id) is None:
        return error("Chat tidak ditemukan", 404)

    limit = min(max(request.args.get("limit", DEFAULT_LIMIT, type=int), 1), 100)
    after_id = request.args.get("after_id", type=int)
    before_id = request.args.get("before_id", type=int)

    if after_id is not None:
        rows = query_all(
            MESSAGE_SELECT + "WHERE m.conversation_id = %s AND m.id > %s ORDER BY m.id ASC LIMIT %s",
            (chat_id, after_id, limit),
        )
    else:
        sql = MESSAGE_SELECT + "WHERE m.conversation_id = %s"
        params: list = [chat_id]
        if before_id is not None:
            sql += " AND m.id < %s"
            params.append(before_id)
        sql += " ORDER BY m.id DESC LIMIT %s"
        params.append(limit)
        rows = list(reversed(query_all(sql, params)))  # tampilkan urut lama → baru

    has_more = after_id is None and len(rows) == limit
    _mark_delivered([chat_id])
    delivered, read_id = _others_progress(chat_id)
    chat_meta = query_one("SELECT type, title FROM conversations WHERE id = %s", (chat_id,))
    chat_type = chat_meta["type"] if chat_meta else "private"
    deleted_ids = [
        r["id"]
        for r in query_all(
            "SELECT id FROM messages WHERE conversation_id = %s AND deleted_at IS NOT NULL",
            (chat_id,),
        )
    ]
    return ok(
        [_clean_message(r) for r in rows],
        delivered_up_to=delivered,
        read_up_to=read_id,
        has_more=has_more,
        peer=_peer_of(chat_id),
        chat_type=chat_type,
        chat_title=chat_meta["title"] if chat_meta else None,
        members=_chat_members(chat_id) if chat_type == "group" else [],
        deleted_ids=deleted_ids,
        peer_typing=_is_peer_typing(chat_id, g.user["id"]),
    )


def _persist_and_notify_message(
    chat_id: int,
    text: str,
    image_url: str | None,
    client_id: str | None,
):
    """Simpan pesan (teks/gambar), siarkan ke WebSocket, dan kirim push FCM."""
    if client_id:
        dup = query_one(
            MESSAGE_SELECT + "WHERE m.sender_id = %s AND m.client_id = %s",
            (g.user["id"], client_id),
        )
        if dup:
            return ok(_clean_message(dup), "Pesan sudah pernah diterima")

    try:
        message_id = execute(
            "INSERT INTO messages (conversation_id, sender_id, body, image_url, client_id) "
            "VALUES (%s, %s, %s, %s, %s)",
            (chat_id, g.user["id"], text, image_url, client_id),
        )
    except IntegrityError:
        dup = query_one(
            MESSAGE_SELECT + "WHERE m.sender_id = %s AND m.client_id = %s",
            (g.user["id"], client_id),
        )
        return ok(_clean_message(dup), "Pesan sudah pernah diterima")

    _clear_typing(chat_id, g.user["id"])
    execute(
        "UPDATE conversation_members SET last_read_message_id = %s, last_delivered_message_id = %s "
        "WHERE conversation_id = %s AND user_id = %s",
        (message_id, message_id, chat_id, g.user["id"]),
    )
    message = _clean_message(query_one(MESSAGE_SELECT + "WHERE m.id = %s", (message_id,)))

    ws_hub.broadcast_per_user(
        chat_id,
        lambda uid: {
            "type": "message",
            "chat_id": chat_id,
            "message": {**message, "is_mine": message["sender_id"] == uid},
        },
    )

    chat = query_one("SELECT type, title FROM conversations WHERE id = %s", (chat_id,))
    receivers = [
        r["user_id"]
        for r in query_all(
            "SELECT user_id FROM conversation_members WHERE conversation_id = %s AND user_id <> %s",
            (chat_id, g.user["id"]),
        )
    ]
    sender_name = message["sender_name"]
    title = sender_name if chat["type"] == "private" else f"{chat['title']}: {sender_name}"
    preview = text[:100] if text else "[Gambar]"
    summary = push_to_users(
        receivers,
        data={
            "type": "chat",
            "chat_id": chat_id,
            "chat_type": chat["type"],
            "message_id": message_id,
            "sender_id": g.user["id"],
            "sender_name": sender_name,
            "chat_title": chat["title"] or sender_name,
        },
        title=title,
        body=preview,
        tag=f"chat_{chat_id}",
    )
    return ok(message, "Pesan terkirim", 201, push=summary)


@bp.post("/chats/<int:chat_id>/messages")
@require_firebase_user
def send_message(chat_id):
    """Body: {"body": "Halo!", "image_url": null, "client_id": "a1b2c3"}."""
    if g.user is None:
        return _need_login_first()
    if _membership(chat_id) is None:
        return error("Chat tidak ditemukan", 404)

    data = request.get_json(silent=True) or {}
    text = str(data.get("body", "")).strip()
    raw_img = data.get("image_url")
    image_url = str(raw_img).strip()[:500] if raw_img else None
    client_id = str(data.get("client_id") or "").strip()[:64] or None
    if not text and not image_url:
        return error("Data tidak valid", 422, {"body": "Pesan tidak boleh kosong"})
    if len(text) > MAX_BODY:
        return error("Data tidak valid", 422, {"body": f"Maksimal {MAX_BODY} karakter"})

    return _persist_and_notify_message(chat_id, text, image_url, client_id)


@bp.post("/chats/<int:chat_id>/images")
@require_firebase_user
def send_image_message(chat_id):
    """Upload gambar (multipart/form-data: image, body opsional, client_id opsional) - Latihan E."""
    if g.user is None:
        return _need_login_first()
    if _membership(chat_id) is None:
        return error("Chat tidak ditemukan", 404)

    caption = str(request.form.get("body", "")).strip()
    client_id = str(request.form.get("client_id") or "").strip()[:64] or None
    if len(caption) > MAX_BODY:
        return error("Data tidak valid", 422, {"body": f"Maksimal {MAX_BODY} karakter"})

    file_storage = request.files.get("image") or request.files.get("file")
    image_url, err = _save_uploaded_image(file_storage)
    if err:
        return error("Data tidak valid", 422, {"image": err})

    return _persist_and_notify_message(chat_id, caption, image_url, client_id)


@bp.patch("/chats/<int:chat_id>/read")
@require_firebase_user
def mark_chat_read(chat_id):
    """Tandai semua pesan di chat ini sudah dibaca (atau sampai last_message_id)."""
    if g.user is None:
        return _need_login_first()
    member = _membership(chat_id)
    if member is None:
        return error("Chat tidak ditemukan", 404)

    body = request.get_json(silent=True) or {}
    max_id = int(
        query_one(
            "SELECT COALESCE(MAX(id), 0) AS max_id FROM messages WHERE conversation_id = %s",
            (chat_id,),
        )["max_id"]
    )
    last_id = body.get("last_message_id")
    # Tidak dikirim → baca semua. Dikirim → tidak boleh melebihi pesan terakhir yang ada.
    last_id = min(last_id, max_id) if isinstance(last_id, int) and not isinstance(last_id, bool) else max_id

    new_read = max(member["last_read_message_id"], last_id)
    if new_read > member["last_read_message_id"]:
        execute(
            "UPDATE conversation_members SET last_read_message_id = %s, "
            "last_delivered_message_id = GREATEST(last_delivered_message_id, %s) WHERE id = %s",
            (new_read, new_read, member["id"]),
        )
        # Siarkan progres baca ke WebSocket agar centang biru instan (pakai MIN per penerima)
        others = [
            r["user_id"]
            for r in query_all(
                "SELECT user_id FROM conversation_members WHERE conversation_id = %s AND user_id <> %s",
                (chat_id, g.user["id"]),
            )
        ]

        def _read_event_for(uid: int) -> dict:
            row_p = query_one(
                "SELECT MIN(last_delivered_message_id) AS d, MIN(last_read_message_id) AS r "
                "FROM conversation_members WHERE conversation_id = %s AND user_id <> %s",
                (chat_id, uid),
            )
            return {
                "type": "read",
                "chat_id": chat_id,
                "reader_id": g.user["id"],
                "delivered_up_to": int(row_p["d"] or 0),
                "read_up_to": int(row_p["r"] or 0),
            }

        ws_hub.broadcast_per_user(chat_id, _read_event_for, exclude_user_id=g.user["id"])
        push_to_users(
            others,
            data={
                "type": "chat_read",
                "chat_id": chat_id,
                "reader_id": g.user["id"],
                "last_read_message_id": new_read,
            },
            data_only=True,
        )
    return ok({"chat_id": chat_id, "last_read_message_id": new_read}, "Ditandai sudah dibaca")


@bp.delete("/chats/<int:chat_id>/messages/<int:message_id>")
@require_firebase_user
def delete_message(chat_id, message_id):
    """Hapus pesan milik sendiri (maksimal 1 jam setelah dikirim)."""
    if g.user is None:
        return _need_login_first()
    if _membership(chat_id) is None:
        return error("Chat tidak ditemukan", 404)

    row = query_one(
        "SELECT id, conversation_id, sender_id, deleted_at, "
        "TIMESTAMPDIFF(SECOND, created_at, NOW()) AS age_sec "
        "FROM messages WHERE id = %s AND conversation_id = %s",
        (message_id, chat_id),
    )
    if row is None:
        return error("Pesan tidak ditemukan", 404)
    if row["sender_id"] != g.user["id"]:
        return error("Hanya pengirim yang dapat menghapus pesan ini", 403)

    if row["deleted_at"] is not None:
        existing = query_one(MESSAGE_SELECT + "WHERE m.id = %s", (message_id,))
        return ok(_clean_message(existing), "Pesan sudah dihapus")

    if int(row["age_sec"] or 0) > DELETE_WINDOW_SECONDS:
        return error("Pesan hanya dapat dihapus maksimal 1 jam setelah dikirim", 403)

    execute(
        "UPDATE messages SET body = %s, image_url = NULL, deleted_at = NOW() "
        "WHERE id = %s AND conversation_id = %s AND sender_id = %s",
        (DELETED_MESSAGE_TEXT, message_id, chat_id, g.user["id"]),
    )
    updated = _clean_message(query_one(MESSAGE_SELECT + "WHERE m.id = %s", (message_id,)))
    ws_hub.broadcast(
        chat_id,
        {
            "type": "deleted",
            "chat_id": chat_id,
            "message_id": message_id,
            "body": DELETED_MESSAGE_TEXT,
        },
    )

    others = [
        r["user_id"]
        for r in query_all(
            "SELECT user_id FROM conversation_members WHERE conversation_id = %s AND user_id <> %s",
            (chat_id, g.user["id"]),
        )
    ]
    summary = push_to_users(
        others,
        data={
            "type": "chat_deleted",
            "chat_id": chat_id,
            "message_id": message_id,
        },
        data_only=True,
    )
    return ok(updated, "Pesan dihapus", push=summary)


@bp.post("/chats/<int:chat_id>/typing")
@require_firebase_user
def send_typing(chat_id):
    """Kirim sinyal 'sedang mengetik...' (push data-only) ke anggota chat lain."""
    if g.user is None:
        return _need_login_first()
    if _membership(chat_id) is None:
        return error("Chat tidak ditemukan", 404)

    _record_typing(chat_id, g.user["id"])
    others = [
        r["user_id"]
        for r in query_all(
            "SELECT user_id FROM conversation_members WHERE conversation_id = %s AND user_id <> %s",
            (chat_id, g.user["id"]),
        )
    ]
    sender_name = g.user.get("name") or g.user.get("email") or "User"
    ws_hub.broadcast(
        chat_id,
        {
            "type": "typing",
            "chat_id": chat_id,
            "user_id": g.user["id"],
            "sender_name": sender_name,
        },
        exclude_user_id=g.user["id"],
    )
    summary = push_to_users(
        others,
        data={
            "type": "typing",
            "chat_id": chat_id,
            "user_id": g.user["id"],
            "sender_name": sender_name,
        },
        data_only=True,
    )
    return ok({"chat_id": chat_id, "typing": True}, "Status mengetik dikirim", push=summary)
