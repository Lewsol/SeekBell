import json
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .store import connect, list_rules, transaction


RSS_URL = "https://www.nodeseek.com/rss.xml"
RSS_LIMIT = 2 * 1024 * 1024


class FeedError(Exception):
    pass


class SummaryText(HTMLParser):
    blocks = {"br", "div", "p", "li", "ul", "ol", "blockquote", "tr", "td", "hr", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden = tag
        elif tag in self.blocks:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        elif tag in self.blocks:
            self.parts.append(" ")

    def handle_data(self, data):
        if self.hidden is None:
            self.parts.append(data)


@dataclass(frozen=True)
class Post:
    id: str
    title: str
    summary: str
    url: str
    boards: tuple[str, ...]
    published: float | None


def categories(element):
    return tuple(dict.fromkeys(category.text.strip() for category in element.findall("category")
                               if category.text and category.text.strip()))


def publication_time(value):
    if value:
        try:
            date = parsedate_to_datetime(value)
            return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, TypeError, OverflowError):
            pass
    return None


def parse_feed(data):
    if b"<!DOCTYPE" in data.upper():
        raise FeedError("RSS 含有不受支持的文档类型")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, LookupError, ValueError):
        raise FeedError("RSS XML 解析失败") from None
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise FeedError("响应缺少 RSS channel")
    boards = set(categories(channel))
    posts = []
    items = channel.findall("item")
    for item in items:
        title = " ".join(item.findtext("title", "").split())
        url = item.findtext("link", "").strip()
        try:
            link = urlsplit(url)
        except ValueError:
            continue
        if (not title or len(url.encode()) > 512 or link.scheme != "https"
                or link.netloc not in {"www.nodeseek.com", "nodeseek.com"}):
            continue
        guid = item.findtext("guid", "").strip() or url
        raw_summary = item.findtext("description", "")
        summary = SummaryText()
        try:
            summary.feed(raw_summary)
            summary.close()
        except AssertionError:
            # A malformed HTML declaration in one summary should not stop the feed.
            pass
        item_boards = categories(item)
        boards.update(item_boards)
        posts.append(Post(guid, title, " ".join("".join(summary.parts).split()), url, item_boards,
                          publication_time(item.findtext("pubDate"))))
    if items and not posts:
        raise FeedError("RSS 中的帖子缺少有效标题或链接")
    return posts, boards


def fetch_feed():
    request = Request(RSS_URL, headers={"User-Agent": "SeekBell/1.0 (NodeSeek RSS reader)",
                                       "Accept": "application/rss+xml, application/xml, text/xml"})
    try:
        with urlopen(request, timeout=10) as response:
            data = response.read(RSS_LIMIT + 1)
    except HTTPError as exc:
        raise FeedError(f"NodeSeek RSS 返回 HTTP {exc.code}") from None
    except (URLError, OSError, HTTPException):
        raise FeedError("无法连接 NodeSeek RSS 或读取超时") from None
    if len(data) > RSS_LIMIT:
        raise FeedError("NodeSeek RSS 响应超过大小限制")
    return data


def matching_rules(post, rules):
    title, summary = post.title.casefold(), post.summary.casefold()

    def contains(term):
        return term.casefold() in title or term.casefold() in summary

    for rule in rules:
        if post.published is not None and post.published < int(rule["active_since"]):
            continue
        if rule["boards"] and not set(post.boards).intersection(rule["boards"]):
            continue
        if all(map(contains, rule["keywords"])) and not any(map(contains, rule["blocked"])):
            yield rule


def save_feed(db, posts, boards, checked_request, checked_at):
    with transaction(db):
        initialized = db.execute("SELECT initialized FROM feed_state WHERE id = 1").fetchone()[0]
        db.executemany("INSERT OR IGNORE INTO boards (name) VALUES (?)", [(board,) for board in boards])
        rules = list_rules(db, enabled_only=True) if initialized else []
        channels = dict(db.execute("SELECT id, name FROM channels"))
        for post in reversed(posts):
            new_post = db.execute("INSERT OR IGNORE INTO posts (id) VALUES (?)", (post.id,)).rowcount
            if not new_post:
                continue
            matches = defaultdict(list)
            for rule in matching_rules(post, rules):
                for channel_id in rule["channel_ids"]:
                    matches[channel_id].append(rule["name"])
            db.executemany(
                """INSERT INTO deliveries (post_id, channel_id, channel_name, title, url, boards, rule_names, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [(post.id, channel_id, channels[channel_id], post.title, post.url, json.dumps(post.boards),
                  json.dumps(names), checked_at) for channel_id, names in matches.items()],
            )
        db.execute(
            """UPDATE feed_state SET initialized = 1, last_checked_at = ?, last_success_at = ?,
               last_error = NULL, checked_request = ? WHERE id = 1""",
            (checked_at, checked_at, checked_request),
        )


def check_feed(path, checked_request=0, fetch=fetch_feed):
    try:
        posts, boards = parse_feed(fetch())
    except FeedError as exc:
        with connect(path) as db:
            db.execute(
                "UPDATE feed_state SET last_checked_at = ?, last_error = ?, checked_request = ? WHERE id = 1",
                (time.time(), str(exc), checked_request),
            )
        return False
    with connect(path) as db:
        save_feed(db, posts, boards, checked_request, time.time())
    return True
