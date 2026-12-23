FROM mcr.microsoft.com/playwright/python:v1.51.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Official Playwright image already includes Chromium & all OS/font dependencies!
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

# Salin kode bot, WFM standalone worker, Lensa ONT worker, Lensa Ops Assign worker & jadwal awal
COPY bot.py config.py wfm_worker.py lensa_worker.py ops_worker.py oss_worker.py provi_rekap.py otp_forwarder.py gsheet_psb.py schedules.json ./

# Pastikan /app dan /app/data writable untuk non-root UID 1000 (Hugging Face Spaces Docker)
RUN mkdir -p /app/data && chmod -R 777 /app

EXPOSE 8080

CMD ["python", "bot.py"]
