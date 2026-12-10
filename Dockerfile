# syntax=docker/dockerfile:1

# --- stage 1: build the Linux ELF samples ----------------------------------
FROM gcc:12-bookworm AS sample-build
WORKDIR /build
COPY sample/scale_sample.c sample/scale_helper_sample.c ./
# Static link so the runtime stage needs no matching glibc.
RUN gcc -O2 -Wall -Wextra -std=gnu11 -static -o scale_sample scale_sample.c \
 && gcc -O2 -Wall -Wextra -std=gnu11 -static -o scale_helper_sample scale_helper_sample.c

# --- stage 2: diagnostic API (stdlib only, no pip installs) -----------------
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SAMPLE_PATH=/app/bin/scale_sample \
    CONFIRMATION=OPEN \
    LINE_TIMEOUT_MS=2000 \
    RECEIPT_TIMEOUT_MS=2000 \
    PORT=8080

WORKDIR /app
COPY --from=sample-build /build/scale_sample /app/bin/scale_sample
COPY --from=sample-build /build/scale_helper_sample /app/bin/scale_helper_sample
COPY service/app.py /app/service/app.py

EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python3", "-I", "-c", "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/health',timeout=2)"]

CMD ["python3", "-I", "/app/service/app.py"]
