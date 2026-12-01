"""Гостевой вход: хеши паролей, сессии, срок и отзыв, перебор; страницы /guest/ и прокси с переписыванием HTML."""

import json

import httpx
import pytest

from datalabs_plugin import guests as gmod
from datalabs_plugin.guests import GuestError, Guests, hash_password, normalize_root, verify_password
from datalabs_plugin.jupyter import guest_limits, server_config, write_kernelspec
from tests.test_app import client  # noqa: F401 — фикстура


class Clock:
    def __init__(self, now: float = 1_800_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def fast_hash(monkeypatch):
    monkeypatch.setattr(gmod, "PBKDF2_ITERATIONS", 1000)
    defaults = list(gmod.hash_password.__defaults__)
    defaults[-1] = 1000
    monkeypatch.setattr(gmod.hash_password, "__defaults__", tuple(defaults))


def test_password_hash():
    stored = hash_password("секрет-1")
    assert stored.startswith("pbkdf2_sha256$") and "секрет" not in stored
    assert verify_password("секрет-1", stored) and not verify_password("секрет-2", stored)
    assert not verify_password("x", "md5$1$00$00") and not verify_password("x", "мусор")


def test_normalize_root():
    assert normalize_root("/учёба/нир/") == "учёба/нир"
    assert normalize_root("/") == "" and normalize_root("") == ""
    with pytest.raises(GuestError):
        normalize_root("учёба/../..")


def test_create_login_revoke(tmp_path):
    clock = Clock()
    store = Guests(tmp_path / "guests.json", clock=clock)
    guest, password = store.create("Ivan", "/учёба/нир", 7, note="НИР")
    assert guest["login"] == "ivan" and guest["root"] == "учёба/нир"
    saved = (tmp_path / "guests.json").read_text(encoding="utf-8")
    assert password not in saved and "pbkdf2_sha256$" in saved
    assert oct((tmp_path / "guests.json").stat().st_mode)[-3:] == "600"
    with pytest.raises(GuestError, match="уже есть"):
        store.create("ivan", "", 7)
    with pytest.raises(GuestError, match="Неверный"):
        store.login("ivan", "не тот")
    with pytest.raises(GuestError, match="Неверный"):
        store.login("nobody", password)

    key, _ = store.login("IVAN", password)
    sid, found = store.session(key)
    assert found["login"] == "ivan" and key not in (tmp_path / "guests.json").read_text(encoding="utf-8")
    assert store.session("чужой-ключ") is None
    assert store.list()[0]["sessions"] == 1 and store.list()[0]["status"] == "активен"

    # новый пароль гасит старые сессии
    _, password2 = store.create("ivan", "", 3, reset=True)
    assert store.session(key) is None and password2 != password
    key2, _ = store.login("ivan", password2)

    guest, dropped = store.revoke("ivan")
    assert guest["revoked_at"] and dropped and store.session(key2) is None
    assert store.list()[0]["status"] == "отозван" and store.active_roots() == set()
    with pytest.raises(GuestError, match="закрыт"):
        store.login("ivan", password2)
    # отозванному можно выдать доступ заново
    store.create("ivan", "учёба/нир", 1)

    # и с диска читается то же
    again = Guests(tmp_path / "guests.json", clock=clock)
    assert again.get("ivan")["root"] == "учёба/нир" and again.active_roots() == {"учёба/нир"}


def test_expiry_and_idle(tmp_path):
    clock = Clock()
    store = Guests(tmp_path / "guests.json", clock=clock)
    _, password = store.create("anna", "", 1)
    key, _ = store.login("anna", password)
    clock.now += gmod.SESSION_IDLE - 60
    assert store.session(key) is not None             # запрос продлевает сессию
    clock.now += gmod.SESSION_IDLE - 60
    assert store.session(key) is not None
    assert store.sweep() == []
    clock.now += gmod.SESSION_IDLE + 1
    assert store.session(key) is None
    assert len(store.sweep()) == 1 and store.data["sessions"] == {}

    clock.now += 86400
    assert store.list()[0]["status"] == "срок истёк"
    with pytest.raises(GuestError, match="срок"):
        store.login("anna", password)


def test_bad_args(tmp_path):
    store = Guests(tmp_path / "guests.json")
    with pytest.raises(GuestError, match="--login"):
        store.create("Иван", "", 7)
    with pytest.raises(GuestError, match="--days"):
        store.create("ivan", "", 0)
    with pytest.raises(GuestError, match="Нет гостя"):
        store.revoke("ivan")


def test_throttle(tmp_path, monkeypatch):
    clock = Clock()
    store = Guests(tmp_path / "guests.json")
    store.throttle.clock = clock
    _, password = store.create("ivan", "", 7)
    for _ in range(gmod.LOGIN_FAILS):
        with pytest.raises(GuestError, match="Неверный"):
            store.login("ivan", "x")
    with pytest.raises(GuestError, match="Слишком много"):
        store.login("ivan", password)               # даже верный пароль — пока окно не прошло
    clock.now += gmod.FAIL_WINDOW + 1
    assert store.login("ivan", password)[0]


def test_guest_server_config_and_kernel(tmp_path):
    text = server_config(base_url="/g/", root_dir=tmp_path, port=1, token="t", data_dir=tmp_path, idle_minutes=0,
                         guest=True)
    assert "c.ServerApp.terminals_enabled = False" in text and "c.LabApp.extension_manager = 'readonly'" in text
    assert "c.ServerApp.terminals_enabled = True" in server_config(
        base_url="/g/", root_dir=tmp_path, port=1, token="t", data_dir=tmp_path, idle_minutes=0)
    prefix, env = guest_limits(1024)
    spec = json.loads((write_kernelspec(tmp_path, prefix, env, 15) / "kernel.json").read_text())
    assert spec["argv"][:4] == ["prlimit", "--data=1073741824", "nice", "-n"] and spec["argv"][4] == "15"
    assert spec["env"]["OPENBLAS_NUM_THREADS"] == "2"
    assert guest_limits(0)[0] == []


# --- страницы и прокси ---------------------------------------------------------------------------------------

def fake_jupyter(module, server):
    """Jupyter гостя подменён: страница с base_url и токеном, редирект, JSON (ответы — потоком, как у сети)."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        base = server.base_url
        if request.url.path == f"{base}lab":
            page = (f'<script id="jupyter-config-data">{{"baseUrl": "{base}", "token": "{server.token}"}}</script>'
                    f'<script src="{base}static/lab/main.js"></script>')
            return httpx.Response(200, headers={"content-type": "text/html; charset=UTF-8", "set-cookie": "_xsrf=1"},
                                  stream=httpx.ByteStream(page.encode()))
        if request.url.path == base:
            return httpx.Response(302, headers={"location": f"{base}lab"}, stream=httpx.ByteStream(b""))
        body = json.dumps({"path": request.url.path}).encode()
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=httpx.ByteStream(body))

    module._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return seen


def test_guest_flow(client, tmp_path, monkeypatch):  # noqa: F811
    module = client.module
    monkeypatch.setattr(module, "_guest_url", lambda: "https://pulse.example/pulse/plugin-apps/datalabs/guest/")
    (tmp_path / "fs" / "учёба" / "нир").mkdir(parents=True)
    monkeypatch.setattr(module.Jupyter, "ensure", lambda self: None)

    no_root = client.post("/commands/guest/create", json={"login": "ivan"})
    assert no_root.status_code == 400 and "--root" in no_root.json()["detail"]
    bad = client.post("/commands/guest/create", json={"login": "ivan", "root": "нет/такой"})
    assert bad.status_code == 400 and "Нет такой папки" in bad.json()["detail"]
    made = client.post("/commands/guest/create", json={"login": "ivan", "root": "учёба/нир", "days": "3"})
    assert made.status_code == 200, made.text
    result = made.json()
    password = result["password"]
    assert result["root"] == "учёба/нир" and result["url"].endswith("/guest/") and "warning" in result

    page = client.get("/guest/")
    assert page.status_code == 200 and 'action="/pulse/plugin-apps/datalabs/guest/login"' in page.text
    wrong = client.post("/guest/login", data={"login": "ivan", "password": "x"})
    assert wrong.status_code == 401 and "Неверный" in wrong.text
    ok = client.post("/guest/login", data={"login": "ivan", "password": password}, follow_redirects=False)
    assert ok.status_code == 303
    location = ok.headers["location"]
    assert location.startswith("/pulse/plugin-apps/datalabs/guest/s/") and location.endswith("/lab")
    key = location.split("/s/")[1].split("/")[0]

    server = module.guest_labs.get("учёба/нир")
    assert server.root_dir == tmp_path / "fs" / "учёба" / "нир" and server.guest
    seen = fake_jupyter(module, server)
    lab = client.get(f"/guest/s/{key}/lab")
    external = f"/pulse/plugin-apps/datalabs/guest/s/{key}/"
    assert lab.status_code == 200 and f'"baseUrl": "{external}"' in lab.text
    assert server.token not in lab.text and server.base_url not in lab.text
    assert f'src="{external}static/lab/main.js"' in lab.text
    assert "set-cookie" not in lab.headers and lab.headers["referrer-policy"] == "no-referrer"
    assert seen[-1].headers["authorization"] == f"token {server.token}"
    root = client.get(f"/guest/s/{key}/", follow_redirects=False)
    assert root.status_code == 302 and root.headers["location"] == f"{external}lab"
    api = client.get(f"/guest/s/{key}/api/contents")
    assert api.json()["path"] == f"{server.base_url}api/contents"

    # чужой ключ — на вход; владелец гостевой сервер не видит, гость — сервер владельца
    assert client.get("/guest/s/nope/lab", headers={"accept": "text/html"}, follow_redirects=False).status_code == 303
    assert client.get("/guest/s/nope/api/contents").status_code == 401

    listed = client.post("/commands/guest/list", json={}).json()
    assert listed["guests"][0]["login"] == "ivan" and "password_hash" not in json.dumps(listed)

    stopped = []
    monkeypatch.setattr(module.Jupyter, "stop", lambda self: stopped.append(self.base_url))
    revoked = client.post("/commands/guest/revoke", json={"login": "ivan"})
    assert revoked.status_code == 200 and stopped == [server.base_url]
    assert client.get(f"/guest/s/{key}/api/contents").status_code == 401


def test_numeric_one_is_not_a_flag(client):  # noqa: F811
    assert client.module._text(1) == "1" and client.module._text(True) is None and client.module._int(1, 7) == 1
