import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS feed_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    initialized INTEGER NOT NULL DEFAULT 0,
    last_checked_at REAL,
    last_success_at REAL,
    last_error TEXT,
    requested INTEGER NOT NULL DEFAULT 0,
    checked_request INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO feed_state (id) VALUES (1);

CREATE TABLE IF NOT EXISTS boards (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS posts (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    keywords TEXT NOT NULL,
    blocked TEXT NOT NULL,
    boards TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    active_since REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rule_channels (
    rule_id INTEGER NOT NULL REFERENCES rules (id) ON DELETE CASCADE,
    channel_id INTEGER NOT NULL REFERENCES channels (id) ON DELETE RESTRICT,
    PRIMARY KEY (rule_id, channel_id)
);
CREATE INDEX IF NOT EXISTS rules_by_channel ON rule_channels (channel_id);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    post_id TEXT NOT NULL REFERENCES posts (id),
    channel_id INTEGER NOT NULL,
    channel_name TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    boards TEXT NOT NULL,
    rule_names TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    finished_at REAL,
    error TEXT,
    UNIQUE (post_id, channel_id)
);
CREATE INDEX IF NOT EXISTS pending_deliveries ON deliveries (id) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS account_bridge (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    uid INTEGER,
    mentions INTEGER NOT NULL DEFAULT 1,
    messages INTEGER NOT NULL DEFAULT 1,
    token_hash TEXT,
    paired_at REAL,
    last_contact_at REAL,
    last_success_at REAL,
    last_error TEXT
);
INSERT OR IGNORE INTO account_bridge (id) VALUES (1);
CREATE TABLE IF NOT EXISTS account_channels (
    channel_id INTEGER PRIMARY KEY REFERENCES channels (id) ON DELETE CASCADE
);
"""


@contextmanager
def connect(path):
    db = sqlite3.connect(path, timeout=8, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys = ON")
        yield db
    finally:
        db.close()


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def initialize(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(SCHEMA)


def feed_status(db):
    row = db.execute("SELECT * FROM feed_state WHERE id = 1").fetchone()
    return {
        "initialized": bool(row["initialized"]),
        "last_checked_at": row["last_checked_at"],
        "last_success_at": row["last_success_at"],
        "last_error": row["last_error"],
        "check_pending": row["requested"] != row["checked_request"],
    }


def list_rules(db, enabled_only=False):
    query = "SELECT * FROM rules"
    if enabled_only:
        query += " WHERE enabled = 1"
    rules = {}
    for row in db.execute(query + " ORDER BY id"):
        rule = dict(row)
        for field in ("keywords", "blocked", "boards"):
            rule[field] = json.loads(rule[field])
        rule["enabled"] = bool(rule["enabled"])
        rule["channel_ids"] = []
        rules[rule["id"]] = rule
    for rule_id, channel_id in db.execute("SELECT rule_id, channel_id FROM rule_channels ORDER BY channel_id"):
        if rule_id in rules:
            rules[rule_id]["channel_ids"].append(channel_id)
    return list(rules.values())


def save_rule(db, rule, rule_id=None):
    with transaction(db):
        fields = (
            rule["name"], json.dumps(rule["keywords"]), json.dumps(rule["blocked"]),
            json.dumps(rule["boards"]), rule["enabled"],
        )
        if rule_id is None:
            cursor = db.execute(
                "INSERT INTO rules (name, keywords, blocked, boards, enabled, active_since) VALUES (?, ?, ?, ?, ?, ?)",
                (*fields, time.time()),
            )
            rule_id = cursor.lastrowid
        else:
            cursor = db.execute(
                """UPDATE rules SET name = ?, keywords = ?, blocked = ?, boards = ?,
                       active_since = CASE WHEN enabled = 0 AND ? = 1 THEN ? ELSE active_since END,
                       enabled = ? WHERE id = ?""",
                (*fields, time.time(), rule["enabled"], rule_id),
            )
            if not cursor.rowcount:
                raise LookupError("规则已不存在")
            db.execute("DELETE FROM rule_channels WHERE rule_id = ?", (rule_id,))
        try:
            db.executemany(
                "INSERT INTO rule_channels (rule_id, channel_id) VALUES (?, ?)",
                [(rule_id, channel_id) for channel_id in rule["channel_ids"]],
            )
        except sqlite3.IntegrityError:
            raise ValueError("所选渠道已不存在，请重新选择") from None
    return rule_id


def set_rule_enabled(db, rule_id, enabled):
    cursor = db.execute(
        """UPDATE rules SET active_since = CASE WHEN enabled = 0 AND ? = 1 THEN ? ELSE active_since END,
           enabled = ? WHERE id = ?""",
        (enabled, time.time(), enabled, rule_id),
    )
    if not cursor.rowcount:
        raise LookupError("规则已不存在")


def get_channel(db, channel_id):
    row = db.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    if row is None:
        raise LookupError("渠道已不存在")
    return {**dict(row), "config": json.loads(row["config"])}


def list_channels(db):
    channels = []
    secret_fields = {"token", "url", "secret", "password", "headers"}
    for row in db.execute("SELECT * FROM channels ORDER BY id"):
        config = json.loads(row["config"])
        public_config = {k: v for k, v in config.items() if k not in secret_fields}
        channels.append({
            "id": row["id"], "name": row["name"], "kind": row["kind"], "config": public_config,
            "saved_secrets": sorted(field for field in secret_fields if config.get(field)),
        })
    return channels


def delete_channel(db, channel_id):
    with transaction(db):
        try:
            cursor = db.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
        except sqlite3.IntegrityError:
            raise ValueError("请先从规则中移除此通知渠道") from None
        if not cursor.rowcount:
            raise LookupError("渠道已不存在")
        db.execute(
            """UPDATE deliveries SET status = 'cancelled', finished_at = ?, error = '通知渠道已删除'
               WHERE channel_id = ? AND status = 'pending'""",
            (time.time(), channel_id),
        )


def list_deliveries(db):
    rows = db.execute("""SELECT id, channel_name, title, url, boards, rule_names, status, created_at,
                                finished_at, error, post_id LIKE 'account:%' AS account_notice
                         FROM deliveries ORDER BY id DESC LIMIT 100""")
    return [
        {**dict(row), "boards": json.loads(row["boards"]), "rule_names": json.loads(row["rule_names"])}
        for row in rows
    ]
