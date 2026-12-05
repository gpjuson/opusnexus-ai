#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# OpusNexus AI - Automated AWS Ubuntu 24.04 Setup & Deployment Script
# Run inside the extracted project folder:
#   chmod +x setup_aws_ubuntu.sh
#   sudo ./setup_aws_ubuntu.sh
# ==============================================================================

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_USER="${SUDO_USER:-ubuntu}"
PORT="${PORT:-8080}"

echo "============================================================"
echo " Installing OpusNexus AI on AWS Ubuntu"
echo " App Directory : ${APP_DIR}"
echo " Service User  : ${APP_USER}"
echo " App Port      : ${PORT} (plus Nginx reverse proxy on port 80)"
echo "============================================================"

# 1. Install OS packages
apt-get update -y
apt-get install -y python3 python3-venv python3-pip nginx unzip curl git

# Install AWS CLI v2 if not already present (for S3 folder sync)
if ! command -v aws >/dev/null 2>&1; then
    echo "--> Installing AWS CLI v2..."
    curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o "/tmp/awscliv2.zip"
    unzip -q -o /tmp/awscliv2.zip -d /tmp
    /tmp/aws/install --update
    rm -rf /tmp/aws /tmp/awscliv2.zip
fi

# 2. Ensure persistent directories exist and belong to APP_USER
mkdir -p "${APP_DIR}/instance" \
         "${APP_DIR}/sources" \
         "${APP_DIR}/server_documents" \
         "${APP_DIR}/static/templates"
chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"

# 3. Create Python virtual environment & install requirements
echo "--> Setting up Python virtual environment (.venv)..."
sudo -u "${APP_USER}" python3 -m venv "${APP_DIR}/.venv"
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/pip" install --upgrade pip
sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/pip" install --no-cache-dir -r "${APP_DIR}/requirements.txt"

# 4. Create systemd service for OpusNexus AI (Gunicorn on port 8080)
echo "--> Configuring systemd service (opusnexus.service)..."
cat >/etc/systemd/system/opusnexus.service <<EOF
[Unit]
Description=OpusNexus AI Web & REST API Server
After=network.target

[Service]
Type=simple
User=${APP_USER}
Group=${APP_USER}
WorkingDirectory=${APP_DIR}
Environment="PORT=${PORT}"
Environment="FLASK_ENV=production"
Environment="PYTHONUNBUFFERED=1"
ExecStart=${APP_DIR}/.venv/bin/gunicorn --bind 0.0.0.0:${PORT} --workers 2 --threads 8 --timeout 0 app:app
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable opusnexus.service
systemctl restart opusnexus.service

# 5. Configure hardened Nginx reverse proxy on Port 80 -> 127.0.0.1:8080
echo "--> Configuring hardened Nginx reverse proxy (port 80 -> ${PORT})..."
cat >/etc/nginx/conf.d/opusnexus_ratelimit.conf <<EOF
limit_req_zone \$binary_remote_addr zone=opus_login_limit:10m rate=10r/m;
limit_req_zone \$binary_remote_addr zone=opus_api_limit:10m rate=20r/s;
EOF

# Initialize IP allowlist (allows internal corporate CIDRs + any custom public IPs)
chmod +x "${APP_DIR}/manage_ip_allowlist.sh"
if [[ ! -f /etc/nginx/conf.d/opusnexus_allowlist.conf ]]; then
    touch /etc/nginx/opusnexus_allowed_ips.txt
    cat >/etc/nginx/conf.d/opusnexus_allowlist.conf <<EOF
geo \$opus_allowed_ip {
    default 0;
    127.0.0.1/32 1;
    10.0.0.0/8 1;
    172.16.0.0/12 1;
    192.168.0.0/16 1;
}
EOF
fi

cat >/etc/nginx/sites-available/opusnexus <<EOF
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;

    server_tokens off;
    http2 off;
    client_max_body_size 150M;

    # Extract real client IP forwarded by AWS API Gateway / NLB
    set_real_ip_from 10.0.0.0/8;
    set_real_ip_from 172.16.0.0/12;
    real_ip_header X-Forwarded-For;
    real_ip_recursive on;

    # Block all non-allowlisted public IPs immediately
    if (\$opus_allowed_ip = 0) {
        return 403;
    }

    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "SAMEORIGIN" always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;

    location ~ ^/api/(login|forgot-password|reset-password) {
        limit_req zone=opus_login_limit burst=10 nodelay;
        proxy_pass http://127.0.0.1:${PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_connect_timeout 60s;
        proxy_send_timeout 60s;
        proxy_read_timeout 60s;
    }

    location /api/ {
        limit_req zone=opus_api_limit burst=40 nodelay;
        proxy_pass http://127.0.0.1:${PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_connect_timeout 600s;
        proxy_send_timeout 600s;
        proxy_read_timeout 600s;
    }

    location / {
        proxy_pass http://127.0.0.1:${PORT};
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_connect_timeout 600s;
        proxy_send_timeout 600s;
        proxy_read_timeout 600s;
    }
}
EOF

rm -f /etc/nginx/sites-enabled/default
ln -sf /etc/nginx/sites-available/opusnexus /etc/nginx/sites-enabled/opusnexus
nginx -t
systemctl enable nginx
systemctl restart nginx

PRIVATE_IP=$(hostname -I | awk '{print $1}')
echo "============================================================"
echo " OpusNexus AI is LIVE!"
echo " - Web UI & REST API (Port 80)   : http://${PRIVATE_IP}"
echo " - Direct Gunicorn (Port ${PORT})   : http://${PRIVATE_IP}:${PORT}"
echo " - Service status                : sudo systemctl status opusnexus"
echo " - Live logs                     : sudo journalctl -u opusnexus -f"
echo "============================================================"
