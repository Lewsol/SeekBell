FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SEEKBELL_DB_PATH=/data/seekbell.sqlite3

WORKDIR /app
COPY seekbell ./seekbell
RUN mkdir /data && chown 10001:10001 /data
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "seekbell", "web"]
