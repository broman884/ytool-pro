FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY downloader.py tools.py server.py index.html README.md ./

ENV PUBLIC_MODE=1
ENV YTOOL_EDITION=pro
ENV PORT=7860
EXPOSE 7860

CMD ["sh", "-c", "python server.py --host 0.0.0.0 --port ${PORT:-7860} --no-browser"]
