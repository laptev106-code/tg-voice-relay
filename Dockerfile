FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server ./server
COPY miniapp ./miniapp

ENV HOST=0.0.0.0
ENV PORT=8080
ENV DATA_DIR=/tmp/tg_voice_relay_data
ENV BOT_MODE=webhook

EXPOSE 8080
CMD ["python", "-m", "server"]
