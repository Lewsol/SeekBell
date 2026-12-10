import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .account import BridgeAuthError, account_status, bridge_request, pair, revoke, save_settings
from .channels import BOARD_LABELS, DeliveryError, channel_config, send_notification
from .store import (
    connect, delete_channel, feed_status, get_channel, initialize, list_channels, list_deliveries,
    list_rules, save_rule, set_rule_enabled, transaction,
)


LOG = logging.getLogger("seekbell.web")
STATIC_DIR = Path(__file__).with_name("static")
STATIC = {
    "/": ("index.html", "text/html"),
    "/static/app.css": ("app.css", "text/css"),
    "/static/app.js": ("app.js", "text/javascript"),
}
SESSION_AGE = 12 * 60 * 60
COOKIE_NAME = "seekbell_session"
ITEM_PATH = re.compile(r"/api/(rules|channels)/([1-9][0-9]{0,17})(?:/(toggle|delete|test))?")
TEST_MESSAGE = {"title": "SeekBell 渠道测试", "boards": [], "rule_names": ["手动测试"], "url": ""}


def text_field(data, field, limit):
    value = data.get(field)
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ValueError("请输入有效的名称")
    if any(char in value for char in "\r\n\0"):
        raise ValueError("名称包含无效字符")
    return value.strip()


def string_list(data, field, limit):
    values = data.get(field, [])
    if not isinstance(values, list):
        raise ValueError("规则字段格式有误")
    normalized = {}
    for value in values:
        if not isinstance(value, str) or any(char in value for char in "\r\n\0"):
            raise ValueError("规则字段包含无效内容")
        value = value.strip()
        if len(value) > limit:
            raise ValueError(f"每个关键词或版块最多 {limit} 个字符")
        if value:
            normalized.setdefault(value.casefold(), value)
    return list(normalized.values())


def rule_input(data):
    keywords = string_list(data, "keywords", 160)
    if not keywords:
        raise ValueError("请至少填写一个关键词")
    ids = data.get("channel_ids")
    if not isinstance(ids, list) or not ids or any(type(item) is not int or not 0 < item < 10**18 for item in ids):
        raise ValueError("请至少选择一个通知渠道")
    return {
        "name": text_field(data, "name", 80), "keywords": keywords, "blocked": string_list(data, "blocked", 160),
        "boards": string_list(data, "boards", 160), "enabled": enabled_input(data),
        "channel_ids": list(dict.fromkeys(ids)),
    }


def enabled_input(data):
    enabled = data.get("enabled")
    if type(enabled) is not bool:
        raise ValueError("规则启停状态无效")
    return enabled


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address, db_path, password, secure_cookie=False):
        self.db_path = db_path
        self.password = password.encode()
        self.key = hashlib.sha256(b"SeekBell session v1\0" + self.password).digest()
        self.secure_cookie = secure_cookie
        self.connections = threading.BoundedSemaphore(32)
        super().__init__(address, Handler)

    def process_request(self, request, client_address):
        if self.connections.acquire(blocking=False):
            try:
                super().process_request(request, client_address)
            except BaseException:
                self.connections.release()
                raise
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def signature(self, value):
        return hmac.digest(self.key, value.encode(), "sha256").hex()


class Handler(BaseHTTPRequestHandler):
    server_version = "SeekBell"
    sys_version = ""
    timeout = 12

    def log_message(self, format, *args):
        pass

    def reply(self, status, body, content_type, cookie=None):
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
                         "object-src 'none'; form-action 'self'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def json_reply(self, status, data, cookie=None):
        self.reply(status, json.dumps(data, ensure_ascii=False).encode(), "application/json", cookie)

    def cookie(self, token, age):
        secure = "; Secure" if self.server.secure_cookie else ""
        return f"{COOKIE_NAME}={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax{secure}"

    def session(self):
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        if COOKIE_NAME not in cookies:
            return None
        token = cookies[COOKIE_NAME].value
        match = re.fullmatch(r"([0-9a-f]{48})\.([0-9]{1,12})\.([0-9a-f]{64})", token)
        if match:
            nonce, expires, signature = match.groups()
            if int(expires) > time.time() and hmac.compare_digest(signature, self.server.signature(f"{nonce}.{expires}")):
                return nonce
        return None

    def path_only(self):
        return self.path.partition("?")[0]

    def do_GET(self):
        try:
            path = self.path_only()
            if path in STATIC:
                filename, content_type = STATIC[path]
                self.reply(200, (STATIC_DIR / filename).read_bytes(), content_type)
            elif path == "/healthz":
                with connect(self.server.db_path) as db:
                    feed_status(db)
                self.json_reply(200, {"ok": True})
            elif path == "/api/state":
                nonce = self.session()
                if nonce is None:
                    self.json_reply(401, {"error": "请登录"})
                    return
                with connect(self.server.db_path) as db:
                    boards = dict(BOARD_LABELS)
                    for row in db.execute("SELECT name FROM boards ORDER BY name"):
                        boards.setdefault(row["name"], row["name"])
                    self.json_reply(200, {"csrf": nonce, "feed": feed_status(db), "boards": boards,
                                          "rules": list_rules(db), "channels": list_channels(db),
                                          "deliveries": list_deliveries(db), "account": account_status(db)})
            else:
                self.json_reply(404, {"error": "页面不存在"})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception:
            LOG.exception("GET request failed")
            self.json_reply(500, {"error": "服务暂时无法读取数据"})

    def read_json(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("请求需要使用 JSON")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 96 * 1024:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, RecursionError):
            raise ValueError("请求格式有误或内容过长") from None
        return data

    def do_POST(self):
        try:
            path = self.path_only()
            if path == "/api/account/bridge":
                data = self.read_json()
                with connect(self.server.db_path) as db:
                    result = bridge_request(db, self.headers.get("Authorization", ""), data)
                self.json_reply(200, result)
                return
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                self.json_reply(403, {"error": "请求来源无效"})
                return
            if path == "/api/login":
                password = self.read_json().get("password")
                if not isinstance(password, str) or not hmac.compare_digest(password.encode(), self.server.password):
                    self.json_reply(401, {"error": "管理密码不正确"})
                    return
                nonce = secrets.token_hex(24)
                token = f"{nonce}.{int(time.time()) + SESSION_AGE}"
                self.json_reply(200, {"ok": True}, self.cookie(f"{token}.{self.server.signature(token)}", SESSION_AGE))
                return
            nonce = self.session()
            if nonce is None:
                self.json_reply(401, {"error": "请登录"})
                return
            csrf = self.headers.get("X-CSRF-Token", "")
            if not hmac.compare_digest(nonce.encode(), csrf.encode()):
                self.json_reply(403, {"error": "会话校验失败，请刷新页面"})
                return
            data = self.read_json()
            if path == "/api/logout":
                self.json_reply(200, {"ok": True}, self.cookie("", 0))
                return
            with connect(self.server.db_path) as db:
                if path == "/api/account/pair":
                    self.json_reply(200, {"script": pair(db, data.get("origin"))})
                    return
                result = self.change(db, path, data)
            self.json_reply(200, result or {"ok": True})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except BridgeAuthError as exc:
            self.json_reply(401, {"error": str(exc)})
        except (ValueError, LookupError, DeliveryError) as exc:
            status = 400 if isinstance(exc, ValueError) else 404 if isinstance(exc, LookupError) else 502
            message = str(exc)
            if isinstance(exc, DeliveryError) and exc.uncertain:
                message += "，请在接收端确认是否收到"
            self.json_reply(status, {"error": message})
        except Exception:
            LOG.exception("POST request failed")
            self.json_reply(500, {"error": "服务暂时无法处理请求"})

    def change(self, db, path, data):
        if path == "/api/account/settings":
            save_settings(db, data)
            return
        if path == "/api/account/revoke":
            revoke(db)
            return
        if path == "/api/check":
            db.execute("UPDATE feed_state SET requested = checked_request + 1 WHERE id = 1")
            return
        if path == "/api/rules":
            save_rule(db, rule_input(data))
            return
        if path == "/api/channels":
            self.save_channel(db, data)
            return
        if path == "/api/channels/test":
            return self.test_channel_draft(db, data)
        match = ITEM_PATH.fullmatch(path)
        if not match:
            raise LookupError("操作不存在")
        resource, item, action = match.groups()
        item_id = int(item)
        if resource == "rules":
            if action == "toggle":
                set_rule_enabled(db, item_id, enabled_input(data))
                return
            if action == "delete":
                if not db.execute("DELETE FROM rules WHERE id = ?", (item_id,)).rowcount:
                    raise LookupError("规则已不存在")
                return
            if action is None:
                save_rule(db, rule_input(data), item_id)
                return
        if resource == "channels":
            if action == "delete":
                delete_channel(db, item_id)
                return
            if action == "test":
                channel = get_channel(db, item_id)
                status = send_notification(channel["kind"], channel["config"], TEST_MESSAGE)
                return {"ok": True, **({"status": status} if type(status) is int else {})}
            if action is None:
                self.save_channel(db, data, item_id)
                return
        raise LookupError("操作不存在")

    @staticmethod
    def test_channel_draft(db, data):
        kind = data.get("kind")
        channel_id = data.get("channel_id")
        if channel_id is not None and (type(channel_id) is not int or not 0 < channel_id < 10**18):
            raise ValueError("渠道编号无效")
        prior = get_channel(db, channel_id) if channel_id is not None else None
        defaults = prior["config"] if prior and kind == prior["kind"] else None
        config = channel_config(kind, data.get("config"), defaults)
        status = send_notification(kind, config, TEST_MESSAGE)
        return {"ok": True, **({"status": status} if type(status) is int else {})}

    @staticmethod
    def save_channel(db, data, channel_id=None):
        name, kind = text_field(data, "name", 80), data.get("kind")
        with transaction(db):
            prior = get_channel(db, channel_id) if channel_id is not None else None
            defaults = prior["config"] if prior and kind == prior["kind"] else None
            config = json.dumps(channel_config(kind, data.get("config"), defaults))
            if channel_id is None:
                db.execute("INSERT INTO channels (name, kind, config) VALUES (?, ?, ?)", (name, kind, config))
            else:
                db.execute("UPDATE channels SET name = ?, kind = ?, config = ? WHERE id = ?",
                           (name, kind, config, channel_id))


def run_web(path, address, port, password, secure_cookie):
    initialize(path)
    with Server((address, port), path, password, secure_cookie) as server:
        LOG.info("Serving the management page on %s:%s", address, port)
        server.serve_forever()
