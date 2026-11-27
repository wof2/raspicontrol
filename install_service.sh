#!/bin/bash
set -e

SERVICE_NAME="raspicontrol"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "=== Installing ${SERVICE_NAME} systemd service ==="
echo "Project directory: ${PROJECT_DIR}"

sudo tee "${SERVICE_FILE}" > /dev/null <<EOF
[Unit]
Description=RaspiControl Bluetooth HID Server
After=bluetooth.service
Requires=bluetooth.service
BindsTo=bluetooth.service

[Service]
Type=simple
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 ${PROJECT_DIR}/server/btk_server.py
WorkingDirectory=${PROJECT_DIR}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable "${SERVICE_NAME}.service"
sudo systemctl start "${SERVICE_NAME}.service"

echo ""
echo "=== Service installed and started ==="
echo "Check status:  sudo systemctl status ${SERVICE_NAME}"
echo "View logs:     sudo journalctl -u ${SERVICE_NAME} -f"
echo "Stop:          sudo systemctl stop ${SERVICE_NAME}"
echo "Disable:       sudo systemctl disable ${SERVICE_NAME}"

# --- Mouse simulation service ---
SIM_SERVICE_NAME="raspicontrol-sim"
SIM_SERVICE_FILE="/etc/systemd/system/${SIM_SERVICE_NAME}.service"

echo ""
echo "=== Installing ${SIM_SERVICE_NAME} systemd service ==="

sudo tee "${SIM_SERVICE_FILE}" > /dev/null <<EOF
[Unit]
Description=RaspiControl Mouse Simulation
After=raspicontrol.service
Requires=raspicontrol.service

[Service]
Type=simple
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 ${PROJECT_DIR}/mouse/mouse_simulate.py
WorkingDirectory=${PROJECT_DIR}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl disable "${SIM_SERVICE_NAME}.service"

echo ""
echo "=== Simulation service installed ==="
echo "Check status:  sudo systemctl status ${SIM_SERVICE_NAME}"
echo "View logs:     sudo journalctl -u ${SIM_SERVICE_NAME} -f"

# --- Optional simulation startup ---
AUTOSTART_SERVICE_NAME="raspicontrol-sim-autostart"
AUTOSTART_SERVICE_FILE="/etc/systemd/system/${AUTOSTART_SERVICE_NAME}.service"

sudo tee "${AUTOSTART_SERVICE_FILE}" > /dev/null <<EOF
[Unit]
Description=RaspiControl Simulation Boot Startup
After=raspicontrol.service
Requires=raspicontrol.service

[Service]
Type=oneshot
ExecCondition=/usr/bin/python3 ${PROJECT_DIR}/simulation_autostart.py
ExecStart=/usr/bin/systemctl start ${SIM_SERVICE_NAME}.service

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable "${AUTOSTART_SERVICE_NAME}.service"

echo "Simulation boot startup follows [simulation] auto_start in config.ini."

# --- GPIO control service ---
GPIO_SERVICE_NAME="raspicontrol-gpio"
GPIO_SERVICE_FILE="/etc/systemd/system/${GPIO_SERVICE_NAME}.service"

echo ""
echo "=== Installing ${GPIO_SERVICE_NAME} systemd service ==="

sudo tee "${GPIO_SERVICE_FILE}" > /dev/null <<EOF
[Unit]
Description=RaspiControl GPIO Button + LED Control
After=raspicontrol.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${PROJECT_DIR}/gpio_control.py
WorkingDirectory=${PROJECT_DIR}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable "${GPIO_SERVICE_NAME}.service"
sudo systemctl start "${GPIO_SERVICE_NAME}.service"

echo ""
echo "=== GPIO service installed and started ==="
echo "Check status:  sudo systemctl status ${GPIO_SERVICE_NAME}"
echo "View logs:     sudo journalctl -u ${GPIO_SERVICE_NAME} -f"
