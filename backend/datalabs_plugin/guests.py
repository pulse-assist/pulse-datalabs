"""Гости: вход в Jupyter по логину и паролю без входа в Пульс.

Владелец (через агента — pulse datalabs guest create|list|revoke) выдаёт гостю логин, пароль и папку «Файлов»;
у доступа есть срок. Пароль хранится хешем (PBKDF2-SHA256), показывается один раз при выдаче.

Вход — страница /guest/ (публичный путь плагина, embed.public_paths). Cookie до плагина не доходят (прокси Пульса
их срезает), поэтому сессия — ключ в адресе: /guest/s/<ключ>/… Ключ случайный, в базе — только его sha256;
сессия живёт, пока гость активен, и гаснет после SESSION_IDLE простоя. Отзыв гостя гасит его сессии сразу.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

PBKDF2_ITERATIONS = 600_000
SESSION_IDLE = 12 * 3600            # секунд без запросов — и сессия гаснет
LOGIN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
MAX_DAYS = 365

# перебор паролей: на логин — LOGIN_FAILS ошибок за FAIL_WINDOW, на всех — GLOBAL_FAILS; дальше вход закрыт
LOGIN_FAILS = 5
GLOBAL_FAILS = 30
FAIL_WINDOW = 15 * 60


class GuestError(ValueError):
    """Неверный логин, срок, папка — понятный текст для агента."""


def hash_password(password: str, salt: bytes | None = None, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt, digest = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate.hex(), digest)


# сравнение с этим хешем, когда логина нет: ответ по времени не выдаёт, есть ли такой гость
_DUMMY = hash_password(secrets.token_urlsafe(16))


def new_password() -> str:
    return secrets.token_urlsafe(12)       # 16 знаков, ~96 бит


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def normalize_root(root: str) -> str:
    """Папка гостя как в «Файлах»: «учёба/нир»; «/» или пусто — все «Файлы» (""). «..» — ошибка."""
    parts = [p for p in str(root or "").strip().replace("\\", "/").split("/") if p not in ("", ".")]
    if ".." in parts:
        raise GuestError(f"Папка за пределами «Файлов»: {root}")
    return "/".join(parts)


def root_title(root: str) -> str:
    return root or "все «Файлы»"


class Throttle:
    """Ошибки входа за последние FAIL_WINDOW секунд: по логину и всего."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.by_login: dict[str, list[float]] = {}
        self.all: list[float] = []
        self._lock = threading.Lock()

    def _fresh(self, items: list[float]) -> list[float]:
        edge = self.clock() - FAIL_WINDOW
        return [t for t in items if t > edge]

    def blocked(self, login: str) -> bool:
        with self._lock:
            self.all = self._fresh(self.all)
            mine = self.by_login[login] = self._fresh(self.by_login.get(login, []))
            return len(mine) >= LOGIN_FAILS or len(self.all) >= GLOBAL_FAILS

    def fail(self, login: str) -> None:
        with self._lock:
            now = self.clock()
            self.all.append(now)
            self.by_login.setdefault(login, []).append(now)

    def clear(self, login: str) -> None:
        with self._lock:
            self.by_login.pop(login, None)


class Guests:
    """guests.json в данных плагина: гости (хеш пароля, папка, срок, отзыв) и сессии (sha256 ключа)."""

    def __init__(self, path: Path, clock=time.time):
        self.path = path
        self.clock = clock
        self.throttle = Throttle()
        self._lock = threading.RLock()
        self._seen: dict[str, float] = {}          # последний запрос сессии — в памяти, на диск при sweep
        self.data = self._load()

    # --- файл -----------------------------------------------------------------------------------------------

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data.setdefault("guests", {})
        data.setdefault("sessions", {})
        return data

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    # --- гости ----------------------------------------------------------------------------------------------

    def active(self, guest: dict | None) -> bool:
        if not guest or guest.get("revoked_at"):
            return False
        expires = _parse(guest.get("expires_at"))
        return expires is None or expires > datetime.fromtimestamp(self.clock(), timezone.utc)

    def get(self, login: str) -> dict | None:
        return self.data["guests"].get(login)

    def create(self, login: str, root: str, days: int, note: str = "", reset: bool = False) -> tuple[dict, str]:
        """Новый гость (или новый пароль — reset): запись и пароль открытым текстом — его показать один раз."""
        login = str(login or "").strip().lower()
        if not LOGIN_RE.match(login):
            raise GuestError("--login — латиница в нижнем регистре, цифры, «.», «_», «-», от 2 до 32 знаков")
        if not 1 <= days <= MAX_DAYS:
            raise GuestError(f"--days — от 1 до {MAX_DAYS} дней")
        with self._lock:
            old = self.get(login)
            if self.active(old) and not reset:
                raise GuestError(f"Гость {login} уже есть и активен: новый пароль — --reset true, закрыть — guest revoke")
            password = new_password()
            now = datetime.fromtimestamp(self.clock(), timezone.utc)
            guest = {
                "login": login,
                "password_hash": hash_password(password),
                "root": normalize_root(root),
                "note": note,
                "created_at": _iso(now),
                "expires_at": _iso(now + timedelta(days=days)),
                "revoked_at": None,
                "last_login": None,
            }
            self.data["guests"][login] = guest
            self._drop_sessions(login)
            self._save()
        self.throttle.clear(login)
        return guest, password

    def revoke(self, login: str) -> tuple[dict, list[str]]:
        """Закрыть доступ: запись остаётся (для списка), сессии — удаляются. Возвращает и хеши погашенных сессий."""
        login = str(login or "").strip().lower()
        with self._lock:
            guest = self.get(login)
            if not guest:
                raise GuestError(f"Нет гостя {login}")
            if not guest.get("revoked_at"):
                guest["revoked_at"] = _iso(datetime.fromtimestamp(self.clock(), timezone.utc))
            dropped = self._drop_sessions(login)
            self._save()
        return guest, dropped

    def public(self, guest: dict) -> dict:
        """Гость для ответа агенту — без хеша."""
        status = "отозван" if guest.get("revoked_at") else ("активен" if self.active(guest) else "срок истёк")
        sessions = sum(1 for s in self.data["sessions"].values() if s["login"] == guest["login"])
        return {"login": guest["login"], "status": status, "root": root_title(guest.get("root", "")),
                "expires_at": guest.get("expires_at"), "created_at": guest.get("created_at"),
                "revoked_at": guest.get("revoked_at"), "last_login": guest.get("last_login"),
                "sessions": sessions, "note": guest.get("note") or ""}

    def list(self) -> list[dict]:
        with self._lock:
            return [self.public(g) for g in sorted(self.data["guests"].values(), key=lambda g: g["created_at"])]

    def active_roots(self) -> set[str]:
        with self._lock:
            return {g.get("root", "") for g in self.data["guests"].values() if self.active(g)}

    # --- вход и сессии --------------------------------------------------------------------------------------

    def login(self, login: str, password: str) -> tuple[str, dict]:
        """Проверка пароля → (ключ сессии, гость). Ошибка — GuestError с текстом для страницы входа."""
        login = str(login or "").strip().lower()
        if self.throttle.blocked(login):
            raise GuestError("Слишком много неудачных попыток — попробуйте через 15 минут")
        with self._lock:
            guest = self.get(login)
        ok = verify_password(str(password or ""), guest["password_hash"] if guest else _DUMMY)
        if not ok or not guest:
            self.throttle.fail(login)
            raise GuestError("Неверный логин или пароль")
        if not self.active(guest):
            raise GuestError("Доступ закрыт или его срок истёк — напишите владельцу")
        self.throttle.clear(login)
        key = secrets.token_urlsafe(24)
        with self._lock:
            now = self.clock()
            self.data["sessions"][key_hash(key)] = {"login": login, "created_at": now, "seen": now}
            guest["last_login"] = _iso(datetime.fromtimestamp(now, timezone.utc))
            self._save()
        return key, guest

    def session(self, key: str) -> tuple[str, dict] | None:
        """Ключ из адреса → (хеш сессии, гость) или None: сессии нет, простаивала, гость отозван или истёк."""
        if not key:
            return None
        sid = key_hash(key)
        with self._lock:
            entry = self.data["sessions"].get(sid)
            if not entry:
                return None
            guest = self.get(entry["login"])
            now = self.clock()
            seen = max(entry.get("seen", 0), self._seen.get(sid, 0))
            if not self.active(guest) or now - seen > SESSION_IDLE:
                return None
            self._seen[sid] = now
            return sid, guest

    def logout(self, key: str) -> str:
        sid = key_hash(key)
        with self._lock:
            if self.data["sessions"].pop(sid, None) is not None:
                self._save()
        return sid

    def _drop_sessions(self, login: str) -> list[str]:
        dropped = [sid for sid, s in self.data["sessions"].items() if s["login"] == login]
        for sid in dropped:
            self.data["sessions"].pop(sid, None)
            self._seen.pop(sid, None)
        return dropped

    def sweep(self) -> list[str]:
        """Убрать погасшие сессии (простой, отзыв, срок) и записать время последних запросов. → их хеши."""
        with self._lock:
            now = self.clock()
            dead = []
            touched = bool(self._seen)
            for sid, entry in list(self.data["sessions"].items()):
                seen = max(entry.get("seen", 0), self._seen.pop(sid, 0))
                entry["seen"] = seen
                if not self.active(self.get(entry["login"])) or now - seen > SESSION_IDLE:
                    dead.append(sid)
                    del self.data["sessions"][sid]
            self._seen.clear()
            if dead or touched:
                self._save()
            return dead
