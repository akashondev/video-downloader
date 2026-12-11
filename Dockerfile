FROM node:22-bookworm-slim AS frontend
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY index.html main.jsx style.css vite.config.js ./
RUN npm run build

FROM python:3.12-slim-bookworm
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY --from=frontend /usr/local/bin/node /usr/local/bin/node
COPY requirements.txt ./
# Use the upstream nightly with the latest YouTube extraction fixes on Render.
RUN pip install --no-cache-dir -r requirements.txt "yt-dlp[default]==2026.12.10.232943.dev0"
COPY app.py streaming.py ./
COPY --from=frontend /app/dist ./dist
USER 10001:10001
ENV HOME=/tmp
CMD ["python", "-B", "-u", "app.py"]
