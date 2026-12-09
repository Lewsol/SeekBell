import fcntl
import json
import logging
import signal
import threading
import time

from .channels import DeliveryError, send_notification
from .feed import check_feed
from .store import connect, initialize, transaction


LOG = logging.getLogger("seekbell.worker")
INTERRUPTED = "投递时服务中断，渠道可能已经收到消息"


def recover_deliveries(path):
    with connect(path) as db:
        db.execute(
            "UPDATE deliveries SET status = 'unknown', error = ?, finished_at = ? WHERE status = 'sending'",
            (INTERRUPTED, time.time()),
        )


def deliver_next(path, send=send_notification):
    with connect(path) as db, transaction(db):
        row = db.execute(
            """SELECT d.*, c.kind, c.config FROM deliveries d
               JOIN channels c ON c.id = d.channel_id
               WHERE d.status = 'pending' ORDER BY d.id LIMIT 1"""
        ).fetchone()
        if row is None:
            return False
        db.execute("UPDATE deliveries SET status = 'sending' WHERE id = ?", (row["id"],))

    config = json.loads(row["config"])
    message = {
        "title": row["title"], "url": row["url"],
        "boards": json.loads(row["boards"]), "rule_names": json.loads(row["rule_names"]),
    }
    if row["post_id"].startswith("account:"):
        message["account_notice"] = True
    status, error = "sent", None
    try:
        send(row["kind"], config, message)
    except DeliveryError as exc:
        status, error = ("unknown" if exc.uncertain else "failed"), str(exc)
    except Exception:
        status, error = "unknown", "投递过程中发生内部错误"
        LOG.error("Unexpected notification error for delivery %s", row["id"])

    with connect(path) as db:
        db.execute("UPDATE deliveries SET status = ?, error = ?, finished_at = ? WHERE id = ?",
                   (status, error, time.time(), row["id"]))
    return True


def poll_loop(path, interval, stop):
    next_check = 0
    backoff = 15
    while not stop.is_set():
        with connect(path) as db:
            requested, checked = db.execute("SELECT requested, checked_request FROM feed_state WHERE id = 1").fetchone()
        if time.monotonic() >= next_check or requested != checked:
            if check_feed(path, requested):
                delay, backoff = interval, 15
            else:
                delay, backoff = backoff, min(2 * backoff, 300)
            next_check = time.monotonic() + delay
        stop.wait(1)


def delivery_loop(path, stop):
    try:
        while not stop.is_set():
            if not deliver_next(path):
                stop.wait(1)
    except Exception:
        LOG.exception("Delivery worker stopped")
        stop.set()


def run_worker(path, interval):
    initialize(path)
    with open(f"{path}.worker.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("同一个数据库已经有 SeekBell 工作进程") from None

        recover_deliveries(path)
        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
        sender = threading.Thread(target=delivery_loop, args=(path, stop), name="notifications")
        sender.start()
        LOG.info("Polling NodeSeek RSS every %s seconds", interval)
        try:
            poll_loop(path, interval, stop)
        finally:
            stop.set()
            sender.join()
