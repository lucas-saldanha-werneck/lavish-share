FROM python:3.12-alpine
RUN adduser -D -u 10001 share && mkdir -p /data && chown share /data
COPY app.py /app/app.py
USER share
ENV DATA_DIR=/data PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1
CMD ["python3", "-u", "/app/app.py"]
