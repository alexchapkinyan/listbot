# ── Use Bookworm (Debian 12) — stable and fully compatible with Playwright ───
FROM python:3.12-slim-bookworm

# Install base dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        wget \
        gnupg \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Pre-download DejaVuSans.ttf locally to prevent runtime downloads & subsetting delays
RUN wget -q -O DejaVuSans.ttf https://github.com/dejavu-fonts/dejavu-fonts/raw/master/resources/ttf/DejaVuSans.ttf

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install Playwright Chromium and its system dependencies
# (We install system deps so local Playwright engine works in Docker without GUI errors)
RUN playwright install chromium && playwright install-deps chromium

COPY . .

CMD ["python", "bot.py"]
