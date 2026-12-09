import base64
import hashlib
import hmac
import http.client
import json
import re
import smtplib
import socket
import ssl
import time
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


CHANNEL_LABELS = {"telegram": "Telegram", "wecom": "企业微信", "smtp": "邮件", "feishu": "飞书"}
BOARD_LABELS = {
    "daily": "日常", "tech": "技术", "info": "情报", "review": "测评", "trade": "交易",
    "carpool": "拼车", "dev": "开发", "photo-share": "贴图", "expose": "曝光",
}
TIMEOUT = 10


class DeliveryError(Exception):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def channel_config(kind, fields, previous=None):
    if not isinstance(kind, str):
        raise ValueError("请选择通知渠道类型")
    if not isinstance(fields, dict):
        raise ValueError("渠道配置格式有误")
    previous = previous or {}

    def field(key, limit=512, trim=True):
        value = fields.get(key, "")
        if not isinstance(value, str) or len(value) > limit or any(ch in value for ch in "\r\n\0"):
            raise ValueError("渠道配置包含无效内容")
        return value.strip() if trim else value

    def secret(key, optional=False, trim=True):
        if optional and fields.get(f"clear_{key}") is True:
            return ""
        return field(key, trim=trim) or previous.get(key, "")

    if kind == "telegram":
        token, chat_id = secret("token"), field("chat_id", 100)
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?[0-9]+|@[A-Za-z0-9_]+", chat_id):
            raise ValueError("请输入有效的 Bot Token 和 Chat ID（数字或 @频道名）")
        return {"token": token, "chat_id": chat_id}

    if kind in {"wecom", "feishu"}:
        url = secret("url")
        try:
            endpoint = urlsplit(url)
        except ValueError:
            raise ValueError("Webhook 地址无效") from None
        if endpoint.scheme != "https" or endpoint.fragment or any(ch.isspace() for ch in url):
            raise ValueError("请输入完整的 HTTPS Webhook 地址")
        if kind == "wecom":
            if (endpoint.netloc.lower() != "qyapi.weixin.qq.com" or endpoint.path != "/cgi-bin/webhook/send"
                    or not parse_qs(endpoint.query).get("key")):
                raise ValueError("请输入企业微信群机器人的 Webhook 地址")
            return {"url": url}
        if (endpoint.netloc.lower() not in {"open.feishu.cn", "open.larksuite.com"}
                or not re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]+", endpoint.path)
                or endpoint.query):
            raise ValueError("请输入飞书或 Lark 自定义机器人的 Webhook 地址")
        return {"url": url, "secret": secret("secret", optional=True)}

    if kind == "smtp":
        host, mode = field("host", 253), field("mode", 16)
        if not re.fullmatch(r"[A-Za-z0-9.:-]+", host) or mode not in {"tls", "starttls", "plain"}:
            raise ValueError("请输入 SMTP 主机并选择连接方式")
        try:
            port = int(field("port", 5))
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise ValueError("SMTP 端口应为 1 到 65535") from None
        sender, recipient = field("sender", 254), field("recipient", 254)
        try:
            if not all(Address(addr_spec=addr).domain for addr in (sender, recipient)):
                raise ValueError
        except (ValueError, IndexError, HeaderParseError):
            raise ValueError("请输入有效的发件人和收件人邮箱地址") from None
        username, password = field("username", 254), secret("password", optional=True, trim=False)
        if bool(username) != bool(password):
            raise ValueError("SMTP 用户名和密码需要同时填写或清空")
        return {
            "host": host, "port": port, "mode": mode, "sender": sender, "recipient": recipient,
            "username": username, "password": password,
        }
    raise ValueError("请选择通知渠道类型")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post_json(url, payload):
    req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
                  headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "SeekBell/1.0"})
    try:
        with build_opener(NoRedirects()).open(req, timeout=TIMEOUT) as response:
            result = json.loads(response.read(65536))
    except HTTPError as exc:
        raise DeliveryError(f"接口返回 HTTP {exc.code}", uncertain=exc.code >= 500) from None
    except URLError as exc:
        if isinstance(exc.reason, (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)):
            raise DeliveryError("无法连接通知接口") from None
        raise DeliveryError("通知连接中断或超时", uncertain=True) from None
    except (OSError, http.client.HTTPException, ValueError):
        raise DeliveryError("未取得有效的接口响应", uncertain=True) from None
    if not isinstance(result, dict):
        raise DeliveryError("未取得有效的接口响应", uncertain=True)
    return result


def utf8_limit(value, limit):
    encoded = value.encode()
    if len(encoded) <= limit:
        return value
    return encoded[: max(0, limit - 3)].decode(errors="ignore") + "…"


def message_text(message, limit):
    title = utf8_limit(message["title"], 500)
    if message.get("account_notice"):
        return f"NodeSeek · {message['rule_names'][0]}\n{title}\n查看：{message['url']}"
    board = utf8_limit("、".join(BOARD_LABELS.get(name, name) for name in message["boards"]) or "未标注", 240)
    front = f"{title}\n版块：{board}\n命中规则："
    end = f"\n原帖：{message['url']}" if message.get("url") else ""
    names = utf8_limit("、".join(message["rule_names"]), limit - len(front.encode()) - len(end.encode()))
    return front + names + end


def send_smtp(config, message):
    mail = EmailMessage()
    mail["Subject"] = f"[SeekBell] {utf8_limit(message['title'], 500)}"
    mail["From"] = config["sender"]
    mail["To"] = config["recipient"]
    mail["Date"] = formatdate(localtime=False)
    mail.set_content(message_text(message, 20000))
    client = None
    try:
        if config["mode"] == "tls":
            client = smtplib.SMTP_SSL(config["host"], config["port"], timeout=TIMEOUT,
                                      context=ssl.create_default_context())
        else:
            client = smtplib.SMTP(config["host"], config["port"], timeout=TIMEOUT)
            if config["mode"] == "starttls":
                client.starttls(context=ssl.create_default_context())
        if config["username"]:
            client.login(config["username"], config["password"])
        client.send_message(mail)
    except smtplib.SMTPResponseException as exc:
        raise DeliveryError(f"SMTP 返回状态码 {exc.smtp_code}") from None
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError, ssl.SSLCertVerificationError):
        raise DeliveryError("SMTP 拒绝收件人或连接配置无效") from None
    except (socket.gaierror, ConnectionRefusedError):
        raise DeliveryError("无法连接 SMTP 服务器") from None
    except (OSError, smtplib.SMTPException):
        raise DeliveryError("SMTP 连接中断或超时", uncertain=True) from None
    finally:
        if client is not None:
            client.close()


def send_notification(kind, config, message):
    if kind == "smtp":
        send_smtp(config, message)
        return
    if kind == "telegram":
        result = post_json(f"https://api.telegram.org/bot{config['token']}/sendMessage", {
            "chat_id": config["chat_id"], "text": message_text(message, 4096),
            "link_preview_options": {"is_disabled": True},
        })
        accepted, code = result.get("ok") is True, result.get("error_code")
    elif kind == "wecom":
        result = post_json(config["url"], {"msgtype": "text", "text": {"content": message_text(message, 2048)}})
        code = result.get("errcode")
        accepted = type(code) is int and code == 0
    elif kind == "feishu":
        data = {"msg_type": "text", "content": {"text": message_text(message, 16000)}}
        if config["secret"]:
            timestamp = str(int(time.time()))
            sign = hmac.digest(f"{timestamp}\n{config['secret']}".encode(), b"", hashlib.sha256)
            data.update(timestamp=timestamp, sign=base64.b64encode(sign).decode())
        result = post_json(config["url"], data)
        code = result.get("code", result.get("StatusCode"))
        accepted = type(code) is int and code == 0
    else:
        raise DeliveryError("通知渠道类型未知")
    if not accepted:
        if type(code) is int:
            raise DeliveryError(f"{CHANNEL_LABELS[kind]} 接口拒绝投递（{code}）")
        raise DeliveryError(f"{CHANNEL_LABELS[kind]} 未确认投递结果", uncertain=True)
