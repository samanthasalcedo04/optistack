#!/bin/bash
# ==============================================================================
# OPTISTACK - INSTALADOR DE ARRANQUE AUTOMÁTICO EN RASPBERRY PI (systemd)
# Hace que el Gateway arranque automáticamente al encender la Raspberry Pi.
# ==============================================================================

set -e
USER_NAME=${SUDO_USER:-$USER}
REPO_DIR="/home/$USER_NAME/optistack"
SERVICE_PATH="/etc/systemd/system/optistack-gateway.service"

echo "Configurando servicio systemd para $USER_NAME en $REPO_DIR..."

sudo bash -c "cat > $SERVICE_PATH" <<EOF
[Unit]
Description=OptiStack 3D Edge Gateway (ESP32 + Barcode Scanner + Azure)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER_NAME
WorkingDirectory=$REPO_DIR
ExecStart=/usr/bin/python3 -u $REPO_DIR/devices/rpi_edge_gateway.py
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable optistack-gateway.service
sudo systemctl restart optistack-gateway.service

echo "✅ Servicio optistack-gateway instalado y ejecutándose."
echo "   Ver logs en vivo: sudo journalctl -u optistack-gateway -f"
