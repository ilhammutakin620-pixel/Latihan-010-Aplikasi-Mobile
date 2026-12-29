"""Hub koneksi WebSocket per ruang chat (Latihan F, flask-sock)."""
import json
import threading
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def dumps_event(event: dict) -> str:
    return json.dumps(event, default=_json_default, ensure_ascii=False)


class ChatWsHub:
    """Menyimpan koneksi WebSocket aktif per chat_id secara thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rooms: dict[int, set[tuple[int, Any]]] = {}

    def join(self, chat_id: int, user_id: int, ws: Any) -> None:
        with self._lock:
            self._rooms.setdefault(chat_id, set()).add((user_id, ws))

    def leave(self, chat_id: int, user_id: int, ws: Any) -> None:
        with self._lock:
            conns = self._rooms.get(chat_id)
            if not conns:
                return
            conns.discard((user_id, ws))
            if not conns:
                self._rooms.pop(chat_id, None)

    def connection_count(self, chat_id: int) -> int:
        with self._lock:
            return len(self._rooms.get(chat_id, ()))

    def broadcast(
        self,
        chat_id: int,
        event: dict,
        exclude_user_id: int | None = None,
    ) -> int:
        return self.broadcast_per_user(
            chat_id,
            lambda _uid: event,
            exclude_user_id=exclude_user_id,
        )

    def broadcast_per_user(
        self,
        chat_id: int,
        build_event: Callable[[int], dict],
        exclude_user_id: int | None = None,
    ) -> int:
        with self._lock:
            targets = list(self._rooms.get(chat_id, ()))
        if not targets:
            return 0

        sent = 0
        dead: list[tuple[int, Any]] = []
        for uid, ws in targets:
            if exclude_user_id is not None and uid == exclude_user_id:
                continue
            try:
                ws.send(dumps_event(build_event(uid)))
                sent += 1
            except Exception:
                dead.append((uid, ws))

        if dead:
            with self._lock:
                conns = self._rooms.get(chat_id)
                if conns:
                    for item in dead:
                        conns.discard(item)
                    if not conns:
                        self._rooms.pop(chat_id, None)
        return sent


ws_hub = ChatWsHub()
