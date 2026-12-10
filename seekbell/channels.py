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
from datetime import datetime, timedelta, timezone
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


CHANNEL_LABELS = {
    "telegram": "Telegram", "wecom": "企业微信", "smtp": "邮件", "feishu": "飞书", "webhook": "自定义 Webhook",
}
FORBIDDEN_HEADERS = {"host", "content-length", "transfer-encoding", "connection"}
TEMPLATE_VAR = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
BEIJING_TZ = timezone(timedelta(hours=8))
BOARD_LABELS = {
    "daily": "日常", "tech": "技术", "info": "情报", "review": "测评", "trade": "交易",
    "carpool": "拼车", "dev": "开发", "photo-share": "贴图", "expose": "曝光",
}
TIMEOUT = 10


class DeliveryError(Exception):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def parse_headers(raw):
    if isinstance(raw, str):
        if len(raw) > 4096 or "\0" in raw:
            raise ValueError("自定义请求头格式有误或内容过长")
        entries = []
        for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            if not line.strip():
                continue
            name, sep, value = line.partition(":")
            if not sep:
                raise ValueError("自定义请求头请按每行「名称: 值」格式填写")
            entries.append((name.strip(), value.strip()))
    elif isinstance(raw, dict):
        entries = []
        total = 0
        for name, value in raw.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError("自定义请求头格式有误")
            if any(ch in name or ch in value for ch in "\r\n\0"):
                raise ValueError("自定义请求头包含无效字符")
            total += len(name) + len(value) + 2
            if total > 4096:
                raise ValueError("自定义请求头内容过长")
            entries.append((name.strip(), value.strip()))
    else:
        raise ValueError("自定义请求头格式有误")

    headers = {}
    seen = set()
    for name, value in entries:
        if len(headers) >= 20:
            raise ValueError("自定义请求头最多填写 20 项")
        if not name or len(name) > 64 or not re.fullmatch(r"[A-Za-z0-9-]+", name):
            raise ValueError("自定义请求头名称无效")
        lower = name.lower()
        if lower in FORBIDDEN_HEADERS:
            raise ValueError(f"不允许自定义 {name} 请求头")
        if lower in seen:
            raise ValueError(f"自定义请求头 {name} 重复")
        if not value or len(value) > 1024:
            raise ValueError(f"自定义请求头 {name} 的值无效")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError(f"自定义请求头 {name} 包含无效控制字符")
        try:
            value.encode("latin-1")
        except UnicodeEncodeError:
            raise ValueError(f"自定义请求头 {name} 的值仅支持 ASCII/Latin-1 字符") from None
        seen.add(lower)
        headers[name] = value
    return headers


def parse_template(raw):
    if not isinstance(raw, str) or len(raw) > 8192 or "\0" in raw:
        raise ValueError("自定义 JSON 模板格式有误或内容过长")
    text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("自定义 JSON 模板格式无效，请填写合法的 JSON 对象") from None
    if not isinstance(parsed, dict):
        raise ValueError("自定义 JSON 模板最外层必须是 JSON 对象")
    return text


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

    def secret(key, optional=False, trim=True, limit=512):
        if optional and fields.get(f"clear_{key}") is True:
            return ""
        return field(key, limit=limit, trim=trim) or previous.get(key, "")

    if kind == "telegram":
        token, chat_id = secret("token"), field("chat_id", 100)
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?[0-9]+|@[A-Za-z0-9_]+", chat_id):
            raise ValueError("请输入有效的 Bot Token 和 Chat ID（数字或 @频道名）")
        return {"token": token, "chat_id": chat_id}

    if kind in {"wecom", "feishu", "webhook"}:
        url = secret("url", limit=1024 if kind == "webhook" else 512)
        try:
            endpoint = urlsplit(url)
            port = endpoint.port
        except ValueError:
            raise ValueError("Webhook 地址无效") from None
        if (endpoint.scheme != "https" or not endpoint.hostname or port == 0
                or not re.fullmatch(r"[A-Za-z0-9.:-]+", endpoint.hostname)
                or endpoint.fragment or any(ch.isspace() for ch in url)):
            raise ValueError("请输入完整的 HTTPS Webhook 地址")
        if kind == "wecom":
            if (endpoint.netloc.lower() != "qyapi.weixin.qq.com" or endpoint.path != "/cgi-bin/webhook/send"
                    or not parse_qs(endpoint.query).get("key")):
                raise ValueError("请输入企业微信群机器人的 Webhook 地址")
            return {"url": url}
        if kind == "feishu":
            if (endpoint.netloc.lower() not in {"open.feishu.cn", "open.larksuite.com"}
                    or not re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]+", endpoint.path)
                    or endpoint.query):
                raise ValueError("请输入飞书或 Lark 自定义机器人的 Webhook 地址")
            return {"url": url, "secret": secret("secret", optional=True)}
        method = (field("method", 16) or previous.get("method") or "POST").upper()
        if method not in {"POST", "GET"}:
            raise ValueError("Webhook 请求方式仅支持 POST 或 GET")
        if fields.get("clear_headers") is True:
            headers = {}
        else:
            raw_headers = fields.get("headers", "")
            parsed_headers = parse_headers(raw_headers)
            headers = parsed_headers if parsed_headers else dict(previous.get("headers") or {})
        template = parse_template(fields.get("template", ""))
        return {"url": url, "method": method, "headers": headers, "template": template}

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


def webhook_context(message, text_limit):
    event = "account" if message.get("account_notice") else "post"
    title = utf8_limit(message["title"], 500)
    text = message_text(message, text_limit)
    url = message.get("url", "")
    board_labels = [BOARD_LABELS.get(name, name) for name in message["boards"]]
    rules = list(message["rule_names"])
    timestamp = int(time.time())
    utc_dt = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    time_utc = utc_dt.strftime("%Y-%m-%d %H:%M:%S")
    time_bj = utc_dt.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    context = {
        "event": event,
        "title": title,
        "text": text,
        "url": url,
        "boards": board_labels,
        "rule_names": rules,
        "timestamp": timestamp,
        "time_utc": time_utc,
        "time_bj": time_bj,
    }
    variables = {
        "event": event,
        "title": title,
        "text": text,
        "url": url,
        "boards": utf8_limit("、".join(board_labels) or "未标注", 240),
        "rules": utf8_limit("、".join(rules), 1000),
        "timestamp": str(timestamp),
        "time_utc": time_utc,
        "time_bj": time_bj,
    }
    return context, variables


def render_webhook_template(template, variables):
    try:
        parsed = json.loads(template)
    except (ValueError, RecursionError):
        raise DeliveryError("自定义 Webhook 模板无效") from None
    if not isinstance(parsed, dict):
        raise DeliveryError("自定义 Webhook 模板无效")

    def render(value):
        if isinstance(value, str):
            return TEMPLATE_VAR.sub(lambda match: variables.get(match[1], match[0]), value)
        if isinstance(value, list):
            return [render(item) for item in value]
        if isinstance(value, dict):
            return {key: render(item) for key, item in value.items()}
        return value

    return render(parsed)


def query_param_value(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def webhook_request_args(config, message):
    method = (config.get("method") or "POST").upper()
    if method not in {"POST", "GET"}:
        raise DeliveryError("自定义 Webhook 请求方式无效")
    context, variables = webhook_context(message, 2048 if method == "GET" else 16000)
    parts = urlsplit(config["url"])
    has_url_var = False

    def substitute_url(match):
        nonlocal has_url_var
        key = match[1]
        if key not in variables:
            return match[0]
        has_url_var = True
        return quote(variables[key], safe="")

    path = TEMPLATE_VAR.sub(substitute_url, parts.path)
    query = TEMPLATE_VAR.sub(substitute_url, parts.query)
    if method == "POST":
        payload = render_webhook_template(config["template"], variables) if config.get("template") else context
        return method, urlunsplit((parts.scheme, parts.netloc, path, query, "")), payload

    if config.get("template"):
        rendered = render_webhook_template(config["template"], variables)
        extra = urlencode([(key, query_param_value(val)) for key, val in rendered.items()])
    elif not has_url_var:
        extra = urlencode(variables)
    else:
        extra = ""
    full_query = f"{query}&{extra}" if query and extra else (query or extra)
    return method, urlunsplit((parts.scheme, parts.netloc, path, full_query, "")), None


def send_webhook(url, method="POST", payload=None, headers=None):
    req_headers = {"User-Agent": "SeekBell/1.0"}
    body = None
    if method == "POST":
        req_headers["Content-Type"] = "application/json; charset=utf-8"
        body = json.dumps(payload, ensure_ascii=False).encode()
    for name, value in (headers or {}).items():
        for existing in list(req_headers):
            if existing.lower() == name.lower():
                del req_headers[existing]
        req_headers[name] = value
    req = Request(url, data=body, method=method, headers=req_headers)
    try:
        with build_opener(NoRedirects()).open(req, timeout=TIMEOUT) as response:
            response.read(4096)
            status = response.status
    except HTTPError as exc:
        raise DeliveryError(f"接口返回 HTTP {exc.code}", uncertain=exc.code >= 500) from None
    except URLError as exc:
        if isinstance(exc.reason, (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)):
            raise DeliveryError("无法连接通知接口") from None
        raise DeliveryError("通知连接中断或超时", uncertain=True) from None
    except (OSError, http.client.HTTPException):
        raise DeliveryError("未取得有效的接口响应", uncertain=True) from None
    if not 200 <= status < 300:
        raise DeliveryError(f"接口返回 HTTP {status}", uncertain=status >= 500)
    return status


def send_notification(kind, config, message):
    if kind == "smtp":
        send_smtp(config, message)
        return None
    if kind == "webhook":
        method, url, payload = webhook_request_args(config, message)
        return send_webhook(url, method, payload, config.get("headers"))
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
