import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

from .store import transaction


SCRIPT = Path(__file__).with_name("static") / "nodeseek-bridge.user.js"
NODESEEK = "https://www.nodeseek.com"
LABELS = {"mention": "@ 提醒", "message": "私信"}
FIELDS = {"mention": "mentions", "message": "messages"}
ERRORS = {
    "login": "请在浏览器重新登录 NodeSeek，确认当前账号与设置的 UID 一致",
    "nodeseek": "浏览器未能读取 NodeSeek 通知",
    "limit": "通知数量超过本轮读取上限，仍会投递已读取的条目",
}


class BridgeAuthError(Exception):
    pass


def positive_id(value):
    return type(value) is int and 0 < value <= (2**53 - 1)


def account_status(db):
    row = db.execute(
        "SELECT uid, mentions, messages, paired_at, last_contact_at, last_success_at, last_error FROM account_bridge"
    ).fetchone()
    return {
        **dict(row), "mentions": bool(row["mentions"]), "messages": bool(row["messages"]),
        "channel_ids": [r[0] for r in db.execute("SELECT channel_id FROM account_channels ORDER BY channel_id")],
    }


def save_settings(db, data):
    uid, mentions, messages = (data.get(key) for key in ("uid", "mentions", "messages"))
    ids = data.get("channel_ids")
    if not positive_id(uid):
        raise ValueError("请输入 NodeSeek 个人主页 /space/ 后面的数字 UID")
    if type(mentions) is not bool or type(messages) is not bool:
        raise ValueError("通知类型无效")
    if not isinstance(ids, list) or any(not positive_id(i) for i in ids):
        raise ValueError("请选择有效的通知渠道")
    if (mentions or messages) and not ids:
        raise ValueError("请至少选择一个通知渠道")
    with transaction(db):
        previous = account_status(db)
        if uid != previous["uid"]:
            reset_pairing(db)
        db.execute("UPDATE account_bridge SET uid = ?, mentions = ?, messages = ? WHERE id = 1",
                   (uid, mentions, messages))
        db.execute("DELETE FROM account_channels")
        try:
            db.executemany("INSERT INTO account_channels (channel_id) VALUES (?)", [(i,) for i in set(ids)])
        except sqlite3.IntegrityError:
            raise ValueError("所选渠道已不存在，请重新选择") from None
        db.execute(
            """UPDATE deliveries SET status = 'cancelled', finished_at = ?, error = '账号通知设置已变更'
               WHERE status = 'pending' AND post_id LIKE 'account:%' AND
                 (channel_id NOT IN (SELECT channel_id FROM account_channels)
                  OR (post_id LIKE 'account:%:mention:%' AND ? = 0)
                  OR (post_id LIKE 'account:%:message:%' AND ? = 0))""",
            (time.time(), mentions, messages),
        )


def reset_pairing(db):
    db.execute("""UPDATE account_bridge SET token_hash = NULL, paired_at = NULL, last_contact_at = NULL,
                       last_success_at = NULL, last_error = NULL WHERE id = 1""")
    db.execute("""UPDATE deliveries SET status = 'cancelled', finished_at = ?, error = '浏览器配对已解除'
                  WHERE status = 'pending' AND post_id LIKE 'account:%'""", (time.time(),))


def revoke(db):
    with transaction(db):
        reset_pairing(db)


def pair(db, origin):
    match = re.fullmatch(r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?", origin) if isinstance(origin, str) else None
    if not match:
        raise ValueError("请使用 HTTPS 地址或本机管理地址下载脚本")
    url = urlsplit(origin)
    try:
        port = url.port
    except ValueError:
        raise ValueError("管理地址的端口无效") from None
    if port == 0:
        raise ValueError("管理地址的端口无效")
    if url.scheme != "https" and url.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError("请使用 HTTPS 地址或本机管理地址下载脚本")
    token = secrets.token_hex(32)
    template = SCRIPT.read_text(encoding="utf-8")
    with transaction(db):
        state = account_status(db)
        if not state["uid"] or not (state["messages"] or state["mentions"]) or not state["channel_ids"]:
            raise ValueError("请先保存 NodeSeek UID、通知类型和接收渠道")
        db.execute(
            """UPDATE account_bridge SET token_hash = ?, paired_at = ?, last_contact_at = NULL,
                      last_success_at = NULL, last_error = NULL WHERE id = 1""",
            (hashlib.sha256(token.encode()).hexdigest(), time.time()),
        )
    return template.replace("__SEEKBELL_CONNECT__", url.hostname).replace(
        "__SEEKBELL_SETTINGS__", json.dumps({"origin": origin, "token": token, "uid": state["uid"]})
    )


def bridge_auth(db, auth):
    matched = re.fullmatch(r"Bearer ([0-9a-f]{64})", auth)
    row = db.execute("SELECT token_hash, uid FROM account_bridge WHERE id = 1").fetchone()
    if not matched or not row["token_hash"]:
        raise BridgeAuthError("浏览器配对已失效")
    digest = hashlib.sha256(matched[1].encode()).hexdigest()
    if not hmac.compare_digest(digest, row["token_hash"]):
        raise BridgeAuthError("浏览器配对已失效")
    return row["uid"]


def event_input(value):
    if not isinstance(value, dict):
        raise ValueError("账号通知格式有误")
    kind, event_id, timestamp = (value.get(key) for key in ("kind", "id", "occurred_at"))
    if kind not in ("message", "mention") or not positive_id(event_id):
        raise ValueError("账号通知格式有误")
    if type(timestamp) not in (int, float) or not 0 < timestamp <= time.time() + 300 or not math.isfinite(timestamp):
        raise ValueError("账号通知时间无效")

    def clean(field, limit):
        content = value.get(field, "")
        if not isinstance(content, str):
            raise ValueError("账号通知格式有误")
        return " ".join(content.split())[:limit]

    actor = clean("actor", 80) or "NodeSeek 用户"
    if kind == "mention":
        post_id, floor = value.get("post_id"), value.get("floor")
        if not positive_id(post_id) or (floor is not None and not positive_id(floor)):
            raise ValueError("帖子编号无效")
        page = (floor + 9) // 10 if floor else 1
        link = f"{NODESEEK}/post-{post_id}-{page}" + (f"#{floor}" if floor else "")
        subject = clean("title", 180) or "帖子"
        title = f"{actor} 在「{subject}」中 @ 了你"
    else:
        peer = value.get("peer")
        if not positive_id(peer):
            raise ValueError("私信发送者编号无效")
        link = f"{NODESEEK}/notification#/message?mode=talk&to={peer}"
        title = f"{actor} 发来一条私信"
    return kind, event_id, timestamp, title, link


def bridge_request(db, auth, data):
    with transaction(db):
        uid = bridge_auth(db, auth)
        if type(data.get("uid")) is not int or data["uid"] != uid:
            raise BridgeAuthError("账号 UID 与配对设置不一致")
        state = account_status(db)
        enabled = [kind for kind, field in FIELDS.items() if state[field] and state["channel_ids"]]
        now = time.time()
        if data.get("action") == "config":
            db.execute("UPDATE account_bridge SET last_contact_at = ? WHERE id = 1", (now,))
            return {"kinds": enabled, "since": state["paired_at"]}
        if data.get("action") != "events":
            raise ValueError("浏览器请求格式有误")
        items, error = data.get("events"), data.get("error")
        if not isinstance(items, list) or len(items) > 200:
            raise ValueError("账号通知数量有误")
        if error is not None and (not isinstance(error, str) or error not in ERRORS):
            raise ValueError("浏览器状态无效")
        error = ERRORS.get(error)
        channel_rows = db.execute(
            "SELECT id, name FROM channels JOIN account_channels ON channels.id = account_channels.channel_id"
        ).fetchall()
        for kind, event_id, timestamp, title, link in map(event_input, items):
            if kind not in enabled or timestamp < state["paired_at"]:
                continue
            post_key = f"account:{uid}:{kind}:{event_id}"
            if not db.execute("INSERT OR IGNORE INTO posts (id) VALUES (?)", (post_key,)).rowcount:
                continue
            db.executemany(
                """INSERT INTO deliveries (post_id, channel_id, channel_name, title, url, boards, rule_names, created_at)
                   VALUES (?, ?, ?, ?, ?, '[]', ?, ?)""",
                [(post_key, row["id"], row["name"], title, link, json.dumps([LABELS[kind]]), now)
                 for row in channel_rows],
            )
        db.execute(
            """UPDATE account_bridge SET last_contact_at = ?, last_error = ?,
               last_success_at = CASE WHEN ? IS NULL THEN ? ELSE last_success_at END WHERE id = 1""",
            (now, error, error, now),
        )
        return {"ok": True}
