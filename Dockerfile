FROM python:3.13-alpine
# The time zone data makes the bus times and "journeys home after" right in summer too.
RUN apk add --no-cache tzdata
WORKDIR /app
COPY app/ /app/
USER 1000:1000
VOLUME /data
ENV DATA_DIR=/data
ENV PORT=8105 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
HEALTHCHECK --interval=60s --timeout=5s --start-period=15s CMD wget -qO- http://127.0.0.1:$PORT/api/health || exit 1
CMD ["python", "server.py"]
