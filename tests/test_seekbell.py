import http.client
import json
import re
import socketserver
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from email import policy
from email.parser import BytesParser
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch

from seekbell.account import BridgeAuthError, account_status, bridge_request, pair, revoke, save_settings
from seekbell.channels import DeliveryError, channel_config, message_text, send_notification
from seekbell.feed import FeedError, check_feed, parse_feed
from seekbell.store import connect, feed_status, initialize, list_deliveries, save_rule, set_rule_enabled
from seekbell.web import Server
from seekbell.worker import deliver_next, poll_loop, recover_deliveries


def rss(*posts):
    channel = ET.SubElement(ET.Element("rss"), "channel")
    ET.SubElement(channel, "category").text = "tech"
    ET.SubElement(channel, "category").text = "trade"
    for post_id, title, summary, boards, published in posts:
        item = ET.SubElement(channel, "item")
        for name, value in {
            "guid": post_id, "title": title, "description": summary,
            "link": f"https://www.nodeseek.com/post-{post_id}-1", "pubDate": formatdate(published, usegmt=True),
        }.items():
            ET.SubElement(item, name).text = value
        for board in boards:
            ET.SubElement(item, "category").text = board
    root = ET.Element("rss", version="2.0")
    root.append(channel)
    return ET.tostring(root, encoding="utf-8")


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "seekbell.sqlite3"
        initialize(self.path)


class FeedAndWorkerTest(DatabaseTest):
    def setUp(self):
        super().setUp()
        with connect(self.path) as db:
            for name in ("主渠道", "备用渠道"):
                db.execute("INSERT INTO channels (name, kind, config) VALUES (?, 'telegram', '{}')", (name,))
            save_rule(db, {"name": "组合", "keywords": ["dmit", "Corona"], "blocked": ["已出", "SOLD"],
                           "boards": ["trade", "tech"], "enabled": True, "channel_ids": [1, 2]})
            save_rule(db, {"name": "单词", "keywords": ["dmit"], "blocked": [],
                           "boards": ["tech"], "enabled": True, "channel_ids": [1]})
            self.paused = save_rule(db, {"name": "停用", "keywords": ["dmit"], "blocked": [], "boards": [],
                                         "enabled": False, "channel_ids": [2]})

    def test_pipeline_and_restart(self):
        recent = time.time() + 5
        old = ("100", "DMIT", "corona", ["tech"], recent)
        self.assertTrue(check_feed(self.path, fetch=lambda: rss(old)))
        with connect(self.path) as db:
            self.assertEqual(list_deliveries(db), [])
        feed = rss(
            ("108", "DMIT only", "", ["trade"], recent),
            ("107", "DMIT", "<p>Corona</p> 已出", ["trade"], recent),
            ("106", "DMIT SOLD", "corona", ["trade"], recent),
            ("105", "DMIT", "corona", ["daily"], recent),
            ("104", "DMIT", "<script>corona</script>", ["trade"], recent),
            ("103", "DMIT", "corona", ["trade"], recent - 60),
            ("102", "DMIT", "offer <b>CoRoNa</b>", ["daily", "tech"], recent),
            ("101", "DMIT", "corona", ["trade"], recent),
            old,
        )
        self.assertTrue(check_feed(self.path, fetch=lambda: feed))
        sent = []

        def send(kind, config, message):
            sent.append(message)

        while deliver_next(self.path, send=send):
            pass
        with connect(self.path) as db:
            deliveries = db.execute("SELECT post_id, channel_id, rule_names, status FROM deliveries ORDER BY id")
            self.assertEqual([(p, c, json.loads(r), s) for p, c, r, s in deliveries], [
                ("101", 1, ["组合"], "sent"), ("101", 2, ["组合"], "sent"),
                ("102", 1, ["组合", "单词"], "sent"), ("102", 2, ["组合"], "sent"),
            ])
            set_rule_enabled(db, self.paused, True)
        self.assertEqual(len(sent), 4)
        self.assertEqual(sent[2], {"title": "DMIT", "url": "https://www.nodeseek.com/post-102-1",
                                   "boards": ["daily", "tech"], "rule_names": ["组合", "单词"]})

        initialize(self.path)
        recover_deliveries(self.path)
        self.assertTrue(check_feed(self.path, fetch=lambda: feed))
        self.assertFalse(deliver_next(self.path, send=send))
        self.assertTrue(check_feed(self.path, fetch=lambda: rss(("109", "DMIT", "", ["daily"], recent))))
        self.assertTrue(deliver_next(self.path, send=send))
        self.assertEqual(sent[-1]["rule_names"], ["停用"])
        self.assertEqual(len(sent), 5)

    def test_failure_does_not_advance_feed_and_success_clears_error(self):
        def unavailable():
            raise FeedError("测试连接失败")

        self.assertFalse(check_feed(self.path, 1, unavailable))
        with connect(self.path) as db:
            status = feed_status(db)
            self.assertFalse(status["initialized"])
            self.assertEqual(status["last_error"], "测试连接失败")
            self.assertIsNotNone(status["last_checked_at"])
        self.assertFalse(check_feed(self.path, fetch=lambda: b"invalid XML"))
        self.assertTrue(check_feed(self.path, fetch=lambda: rss()))
        with connect(self.path) as db:
            status = feed_status(db)
            self.assertTrue(status["initialized"])
            self.assertIsNone(status["last_error"])
            self.assertEqual(status["last_success_at"], status["last_checked_at"])

    def test_ambiguous_delivery_does_not_resend_after_restart(self):
        check_feed(self.path, fetch=lambda: rss())
        recent = time.time() + 5
        check_feed(self.path, fetch=lambda: rss(("110", "DMIT", "Corona", ["trade"], recent)))
        with connect(self.path) as db:
            db.execute("UPDATE deliveries SET status = 'sending' WHERE channel_id = 1")
        recover_deliveries(self.path)

        def send(*args):
            raise DeliveryError("响应超时", uncertain=True)

        self.assertTrue(deliver_next(self.path, send=send))
        self.assertFalse(deliver_next(self.path, send=send))
        with connect(self.path) as db:
            self.assertEqual([row["status"] for row in list_deliveries(db)], ["unknown", "unknown"])

    def test_automatic_retry_schedule(self):
        now = 0
        attempts = []

        class Stop:
            def is_set(self):
                return now > 109

            def wait(self, delay):
                nonlocal now
                now += delay

        def attempt(path, request):
            attempts.append(now)
            return len(attempts) >= 3

        with patch("seekbell.worker.time.monotonic", side_effect=lambda: now), patch(
            "seekbell.worker.check_feed", side_effect=attempt
        ):
            poll_loop(self.path, 60, Stop())
        self.assertEqual(attempts, [0, 15, 45, 105])

    def test_boards_from_channel_and_items(self):
        posts, boards = parse_feed(rss(("1", "Title", "<p>one</p><p><b>two</b></p>", ["new"], time.time())))
        self.assertEqual(boards, {"tech", "trade", "new"})
        self.assertEqual(posts[0].summary, "one two")


class ChannelTest(unittest.TestCase):
    message = {"title": "DMIT Corona", "boards": ["trade"], "rule_names": ["组合", "单词"],
               "url": "https://www.nodeseek.com/post-102-1"}

    def test_webhook_shapes_and_provider_acknowledgements(self):
        cases = [
            ("telegram", {"token": "123:mock_token", "chat_id": "-10042"}, {"ok": True},
             ("text",), "https://api.telegram.org/"),
            ("wecom", {"url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=mock"}, {"errcode": 0},
             ("text", "content"), "https://qyapi.weixin.qq.com/"),
            ("feishu", {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/mock", "secret": "mock_signing_key"},
             {"code": 0}, ("content", "text"), "https://open.feishu.cn/"),
        ]
        for kind, settings, response, text_path, host in cases:
            with self.subTest(kind=kind), patch("seekbell.channels.post_json", return_value=response) as post:
                config = channel_config(kind, settings)
                send_notification(kind, config, self.message)
                url, body = post.call_args.args
                self.assertTrue(url.startswith(host))
                if kind == "feishu":
                    self.assertTrue(body["timestamp"].isdigit())
                    self.assertTrue(body["sign"])
                for field in text_path:
                    body = body[field]
                for expected in ("DMIT Corona", "交易", "组合、单词", self.message["url"]):
                    self.assertIn(expected, body)
        with patch("seekbell.channels.post_json", return_value={"errcode": 40014, "errmsg": "private"}):
            with self.assertRaisesRegex(DeliveryError, r"40014") as rejected:
                send_notification("wecom", cases[1][1], self.message)
            self.assertNotIn("private", str(rejected.exception))

    def test_smtp_delivery(self):
        received = []

        class SMTPHandler(socketserver.StreamRequestHandler):
            def handle(self):
                self.wfile.write(b"220 seekbell.local ready\r\n")
                for line in self.rfile:
                    command = line.split(maxsplit=1)[0].upper()
                    if command in {b"EHLO", b"HELO", b"MAIL", b"RCPT"}:
                        self.wfile.write(b"250 OK\r\n")
                    elif command == b"DATA":
                        self.wfile.write(b"354 End with a period\r\n")
                        body = []
                        for content in self.rfile:
                            if content == b".\r\n":
                                break
                            body.append(content)
                        received.append(b"".join(body))
                        self.wfile.write(b"250 Accepted\r\n")
                    else:
                        self.wfile.write(b"500 Unsupported command\r\n")

        try:
            server = socketserver.TCPServer(("127.0.0.1", 0), SMTPHandler)
        except PermissionError:
            self.skipTest("当前环境限制监听本地 TCP")
        with server:
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            config = channel_config("smtp", {
                "host": "127.0.0.1", "port": str(server.server_address[1]), "mode": "plain",
                "sender": "seekbell@example.com", "recipient": "test@example.com",
            })
            send_notification("smtp", config, self.message)
            thread.join(timeout=3)
        mail = BytesParser(policy=policy.default).parsebytes(received[0])
        self.assertEqual(mail["Subject"], "[SeekBell] DMIT Corona")
        self.assertEqual(mail["To"], "test@example.com")
        self.assertIn("命中规则：组合、单词", mail.get_content())
        self.assertIn(self.message["url"], mail.get_content())


class AccountBridgeTest(DatabaseTest):
    @staticmethod
    def script_token(script):
        return "Bearer " + re.search(r'"token": "([0-9a-f]{64})"', script)[1]

    def test_bridge_filters_history_deduplicates_and_omits_private_text(self):
        with connect(self.path) as db:
            db.execute("INSERT INTO channels (name, kind, config) VALUES ('测试', 'telegram', '{}')")
            save_settings(db, {"uid": 42, "mentions": True, "messages": True, "channel_ids": [1]})
            script = pair(db, "https://seekbell.example")
            self.assertIn("// @connect      seekbell.example", script)
            auth = self.script_token(script)
            config = bridge_request(db, auth, {"uid": 42, "action": "config"})
            self.assertEqual(config["kinds"], ["mention", "message"])
            self.assertNotIn(auth.split()[1], str(account_status(db)))
            with self.assertRaises(BridgeAuthError):
                bridge_request(db, auth, {"uid": 43, "action": "config"})

            message = {"kind": "message", "id": 7, "peer": 11, "actor": "Alice", "content": "private marker",
                       "occurred_at": config["since"] + 1}
            mention = {"kind": "mention", "id": 7, "post_id": 100, "floor": 21, "actor": "Bob", "title": "示例帖",
                       "occurred_at": config["since"] + 2}
            payload = {"uid": 42, "action": "events", "error": None, "events": [
                {**message, "id": 6, "occurred_at": config["since"] - 1}, message, mention,
            ]}
            bridge_request(db, auth, payload)

        initialize(self.path)
        with connect(self.path) as db:
            bridge_request(db, auth, payload)
            deliveries = list_deliveries(db)
            self.assertEqual(len(deliveries), 2)
            self.assertTrue(all(row["account_notice"] for row in deliveries))
            self.assertNotIn("private marker", str(deliveries))
            self.assertTrue(deliveries[0]["url"].endswith("/post-100-3#21"))
            self.assertTrue(deliveries[1]["url"].endswith("/notification#/message?mode=talk&to=11"))
            self.assertIsNotNone(account_status(db)["last_success_at"])

        forwarded = []
        while deliver_next(self.path, send=lambda kind, config, message: forwarded.append(message_text(message, 2048))):
            pass
        self.assertEqual(len(forwarded), 2)
        self.assertIn("NodeSeek · 私信", forwarded[0])
        self.assertIn("NodeSeek · @ 提醒", forwarded[1])

    def test_pairing_rotation_settings_and_status_errors(self):
        with connect(self.path) as db:
            db.execute("INSERT INTO channels (name, kind, config) VALUES ('测试', 'telegram', '{}')")
            settings = {"uid": 42, "mentions": False, "messages": True, "channel_ids": [1]}
            save_settings(db, settings)
            first = self.script_token(pair(db, "http://127.0.0.1:8765"))
            with self.assertRaises(ValueError):
                pair(db, "http://seekbell.example")
            auth = self.script_token(pair(db, "https://seekbell.example"))
            with self.assertRaises(BridgeAuthError):
                bridge_request(db, first, {"uid": 42, "action": "config"})
            config = bridge_request(db, auth, {"uid": 42, "action": "config"})
            self.assertEqual(config["kinds"], ["message"])
            bridge_request(db, auth, {"uid": 42, "action": "events", "events": [], "error": "login"})
            self.assertIn("重新登录", account_status(db)["last_error"])
            self.assertIsNone(account_status(db)["last_success_at"])
            message = {"kind": "message", "id": 7, "actor": "A", "peer": 11, "occurred_at": config["since"] + 1}
            bridge_request(db, auth, {"uid": 42, "action": "events", "events": [message]})
            self.assertIsNone(account_status(db)["last_error"])
            save_settings(db, {**settings, "messages": False, "channel_ids": []})
            self.assertEqual(list_deliveries(db)[0]["status"], "cancelled")
            self.assertEqual(bridge_request(db, auth, {"uid": 42, "action": "config"})["kinds"], [])
            revoke(db)
            with self.assertRaises(BridgeAuthError):
                bridge_request(db, auth, {"uid": 42, "action": "config"})


class ManagementTest(DatabaseTest):
    def test_management_http(self):
        try:
            server = Server(("127.0.0.1", 0), self.path, "seekbell-test-password")
        except PermissionError:
            self.skipTest("当前环境限制监听本地 TCP")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        cookies, csrf = "", ""

        def request(path, data=None, status=200, json_response=True):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                headers = {"Cookie": cookies, "X-CSRF-Token": csrf}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                conn.request("GET" if data is None else "POST", path,
                             json.dumps(data) if data is not None else None, headers)
                response = conn.getresponse()
                self.assertEqual(response.status, status, path)
                raw = response.read()
                return (json.loads(raw) if json_response else raw), response.getheader("Set-Cookie")
            finally:
                conn.close()

        self.assertIn(b"SeekBell", request("/", json_response=False)[0])
        self.assertEqual(request("/healthz")[0], {"ok": True})
        request("/api/state", status=401)
        request("/api/account/pair", {"origin": "https://seekbell.example"}, status=401)
        request("/api/account/bridge", {"uid": 42, "action": "config"}, status=401)
        request("/api/login", {"password": "incorrect"}, status=401)
        _, cookie = request("/api/login", {"password": "seekbell-test-password"})
        cookies = cookie.split(";")[0]
        request("/api/check", {}, status=403)
        csrf = request("/api/state")[0]["csrf"]
        request("/api/check", {})
        self.assertTrue(request("/api/state")[0]["feed"]["check_pending"])
        request("/api/channels", {"name": "Telegram", "kind": "telegram",
                                  "config": {"token": "123:do_not_disclose", "chat_id": "-42"}})
        channel = request("/api/state")[0]["channels"][0]
        self.assertNotIn("token", channel["config"])
        self.assertEqual(channel["saved_secrets"], ["token"])
        channel_api = f"/api/channels/{channel['id']}"
        request("/api/account/settings", {"uid": 42, "mentions": True, "messages": True,
                                          "channel_ids": [channel["id"]]})
        script, _ = request("/api/account/pair", {"origin": "https://seekbell.example"})
        self.assertIn("GM_xmlhttpRequest", script["script"])
        request("/api/account/revoke", {})
        request(channel_api, {"name": "Telegram 新名", "kind": "telegram", "config": {"chat_id": "-77"}})
        with patch("seekbell.web.send_notification") as send:
            request(f"{channel_api}/test", {})
            self.assertEqual(send.call_args.args[1], {"token": "123:do_not_disclose", "chat_id": "-77"})
        rule = {"name": "组合", "keywords": ["DMIT", "dmit", "corona"], "blocked": ["已出"],
                "boards": ["trade", "tech"], "enabled": True, "channel_ids": [channel["id"]]}
        request("/api/rules", rule)
        rule_live = request("/api/state")[0]["rules"][0]
        self.assertEqual(rule_live["keywords"], ["DMIT", "corona"])
        rule_api = f"/api/rules/{rule_live['id']}"
        request(f"{channel_api}/delete", {}, status=400)
        request(f"{rule_api}/toggle", {"enabled": False})
        self.assertFalse(request("/api/state")[0]["rules"][0]["enabled"])
        request(rule_api, {**rule, "name": "修改规则", "enabled": False})
        self.assertEqual(request("/api/state")[0]["rules"][0]["name"], "修改规则")
        request(f"{rule_api}/delete", {})
        request(f"{channel_api}/delete", {})
        self.assertEqual(request("/api/state")[0]["channels"], [])
        _, cookie = request("/api/logout", {})
        self.assertIn("Max-Age=0", cookie)
