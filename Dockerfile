FROM python:3.12-alpine
RUN apk add --no-cache rclone ca-certificates bash ffmpeg
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir -r requirements.txt 2>/dev/null || pip install --no-cache-dir flask requests mutagen beautifulsoup4
RUN chmod +x /app/start.sh
EXPOSE 8765
ENTRYPOINT ["/app/start.sh"]
