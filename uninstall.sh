#!/bin/bash
#
# Reverse configuration changes made by setup.sh and install_service.sh
#

echo "=== Stopping and removing simulation boot startup ==="
if systemctl is-enabled raspicontrol-sim-autostart.service &>/dev/null; then
    sudo systemctl disable --now raspicontrol-sim-autostart.service
fi
sudo rm -f /etc/systemd/system/raspicontrol-sim-autostart.service

echo "=== Stopping and removing simulation service ==="
if systemctl is-enabled raspicontrol-sim.service &>/dev/null; then
    sudo systemctl disable raspicontrol-sim.service
fi
if systemctl is-active --quiet raspicontrol-sim.service; then
    sudo systemctl stop raspicontrol-sim.service
fi
sudo rm -f /etc/systemd/system/raspicontrol-sim.service

echo "=== Stopping and removing GPIO control service ==="
if systemctl is-enabled raspicontrol-gpio.service &>/dev/null; then
    sudo systemctl disable --now raspicontrol-gpio.service
    echo "GPIO service disabled and stopped."
else
    echo "GPIO service not installed, skipping."
fi
sudo rm -f /etc/systemd/system/raspicontrol-gpio.service

echo "=== Restoring ACT LED ==="
if [ -w /sys/class/leds/ACT/trigger ]; then
    echo mmc0 | sudo tee /sys/class/leds/ACT/trigger > /dev/null
    echo "ACT LED restored to mmc0."
fi

echo "=== Stopping and removing systemd service ==="
if systemctl is-enabled raspicontrol.service &>/dev/null; then
    sudo systemctl disable --now raspicontrol.service
    echo "Service disabled and stopped."
else
    echo "Service not installed, skipping."
fi
sudo rm -f /etc/systemd/system/raspicontrol.service
sudo systemctl daemon-reload

echo "=== Removing D-BUS config ==="
sudo rm -f /etc/dbus-1/system.d/wof2.raspicontrol.service.conf
sudo systemctl restart dbus.service

echo "=== Restoring Bluetooth service (re-enabling audio plugins) ==="
sudo rm -f /etc/systemd/system/bluetooth.service.d/raspibt.conf
sudo rmdir /etc/systemd/system/bluetooth.service.d 2>/dev/null || true
sudo systemctl daemon-reload
sudo systemctl restart bluetooth.service

echo "=== Removing all Bluetooth pairings ==="
for mac in $(bluetoothctl devices Paired 2>/dev/null | awk '{print $2}'); do
    echo "Removing $mac..."
    bluetoothctl remove "$mac"
done

echo ""
echo "=== Uninstall complete ==="
echo "Bluetooth is back to default configuration."
echo "Installed packages were kept. Remove manually if needed:"
echo "  sudo apt-get remove bluez-tools python3-dbus python3-pyudev python3-evdev python3-gi"
