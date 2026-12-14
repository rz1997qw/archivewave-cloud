#!/bin/bash
set -e
mkdir -p /app/downloads

export RCLONE_CONFIG_R2_TYPE=s3
export RCLONE_CONFIG_R2_PROVIDER=Cloudflare
export RCLONE_CONFIG_R2_ACCESS_KEY_ID="${R2_ACCESS_KEY_ID}"
export RCLONE_CONFIG_R2_SECRET_ACCESS_KEY="${R2_SECRET_ACCESS_KEY}"
export RCLONE_CONFIG_R2_ENDPOINT="${R2_ENDPOINT}"
export RCLONE_CONFIG_R2_ACL=private

# Pantau folder hasil download setiap 15 detik; pindahkan otomatis ke Cloudflare R2
(
  while true; do
    sleep 15
    if [ "$(ls -A /app/downloads 2>/dev/null)" ]; then
      rclone move /app/downloads "r2:${R2_BUCKET}" --delete-empty-src-dirs --min-age 5s || true
    fi
  done
) &

exec python /app/app.py
