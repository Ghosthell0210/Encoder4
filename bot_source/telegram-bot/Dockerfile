FROM python:3.11-slim

WORKDIR /app

RUN (sed -i 's/Components: main$/Components: main non-free non-free-firmware/' /etc/apt/sources.list.d/debian.sources 2>/dev/null || true) \
    && apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg git p7zip-full unrar nodejs ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -c "import io, os, platform, urllib.request, zipfile; arch = 'aarch64' if platform.machine().lower() in ('aarch64', 'arm64') else 'x86_64'; url = f'https://github.com/denoland/deno/releases/latest/download/deno-{arch}-unknown-linux-gnu.zip'; data = urllib.request.urlopen(url, timeout=120).read(); zf = zipfile.ZipFile(io.BytesIO(data)); open('/usr/local/bin/deno', 'wb').write(zf.read('deno')); os.chmod('/usr/local/bin/deno', 0o755)"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV DATA_DIR=/app/data \
    WORK_DIR=/app/temp_work \
    LINKS_DIR=/app/temp_links \
    WORKSPACE_DIR=/app/data/workspace

CMD ["python3", "supervisor.py"]
