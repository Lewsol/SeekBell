import argparse
import logging
import os

from .web import run_web
from .worker import run_worker


def setting(name, default, low, high):
    try:
        value = int(os.getenv(name, str(default)))
        if low <= value <= high:
            return value
    except ValueError:
        pass
    raise SystemExit(f"{name} 必须是 {low} 到 {high} 之间的整数")


def main():
    parser = argparse.ArgumentParser(prog="seekbell")
    parser.add_argument("service", choices=("web", "worker"))
    args = parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    path = os.getenv("SEEKBELL_DB_PATH", "data/seekbell.sqlite3")
    if args.service == "web":
        password = os.getenv("SEEKBELL_ADMIN_PASSWORD")
        if not password:
            raise SystemExit("请设置 SEEKBELL_ADMIN_PASSWORD")
        run_web(path, os.getenv("SEEKBELL_BIND", "127.0.0.1"), setting("SEEKBELL_PORT", 8765, 1, 65535),
                password, os.getenv("SEEKBELL_SECURE_COOKIE") == "1")
    else:
        run_worker(path, setting("SEEKBELL_POLL_SECONDS", 60, 30, 3600))


if __name__ == "__main__":
    main()
