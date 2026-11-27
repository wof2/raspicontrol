#!/usr/bin/python3
"""
GPIO button + ACT LED control for raspicontrol simulation.

Button: GPIO 17 (pin 11) to GND (pin 9), internal pull-up, active low.
LED:    Built-in ACT (green) via sysfs.

Short press: toggle mouse simulation service (raspicontrol-sim).
Long press (5s+): shutdown Raspberry Pi.
The HID server (raspicontrol) stays running independently.

LED states:
  - Quick blink  = simulation active
  - Double flash = simulation blocked by a time limit
  - Off          = simulation stopped
  - Solid ON     = shutdown in progress (hold 5s)
"""

import RPi.GPIO as GPIO
import subprocess
import time
import signal
import sys

from simulation_limits import SimulationLimits

BUTTON_PIN = 17
DEBOUNCE_MS = 300
POLL_INTERVAL = 0.05  # 50ms button poll
LONG_PRESS_SEC = 5.0  # hold for shutdown
LED_PATH = "/sys/class/leds/ACT"
LED_BLINK_INTERVAL = 0.2  # seconds per blink cycle (quick blink)
LIMIT_CHECK_INTERVAL = 300.0

SIM_SERVICE = "raspicontrol-sim"


def led_init():
    """Take over ACT LED by setting trigger to none."""
    with open(LED_PATH + "/trigger", "w") as f:
        f.write("none")
    led_set(False)


def led_restore():
    """Restore ACT LED to default mmc0 trigger."""
    try:
        with open(LED_PATH + "/trigger", "w") as f:
            f.write("mmc0")
    except OSError:
        pass


def led_set(on):
    try:
        with open(LED_PATH + "/brightness", "w") as f:
            f.write("1" if on else "0")
    except OSError:
        pass


def is_sim_running():
    return subprocess.run(
        ["systemctl", "is-active", "--quiet", SIM_SERVICE],
        capture_output=True
    ).returncode == 0


def toggle_sim():
    if is_sim_running():
        subprocess.run(["systemctl", "stop", SIM_SERVICE])
    else:
        subprocess.run(["systemctl", "start", SIM_SERVICE])


def limit_led_on(now):
    """Two short flashes every two seconds."""
    phase = now % 2.0
    return phase < 0.1 or 0.2 <= phase < 0.3


def cleanup(_sig=None, _frame=None):
    led_restore()
    GPIO.cleanup()
    sys.exit(0)


def main():
    signal.signal(signal.SIGTERM, cleanup)
    signal.signal(signal.SIGINT, cleanup)

    GPIO.setmode(GPIO.BCM)
    GPIO.setup(BUTTON_PIN, GPIO.IN, pull_up_down=GPIO.PUD_UP)

    limits = SimulationLimits.from_config()
    led_init()

    last_press_time = 0
    blink_state = False
    blink_timer = 0
    last_limit_check = float("-inf")
    last_window = None
    was_running = False
    blocked_reason = None

    try:
        while True:
            # --- Button handling ---
            if GPIO.input(BUTTON_PIN) == GPIO.LOW:
                now = time.monotonic()
                if now - last_press_time > DEBOUNCE_MS / 1000:
                    press_start = time.monotonic()
                    led_set(True)  # solid ON while holding
                    # Wait for release or long press
                    while GPIO.input(BUTTON_PIN) == GPIO.LOW:
                        held = time.monotonic() - press_start
                        if held >= LONG_PRESS_SEC:
                            print("Long press — graceful shutdown")
                            subprocess.run(["systemctl", "stop", SIM_SERVICE])
                            subprocess.run(["systemctl", "stop", "raspicontrol"])
                            led_restore()
                            GPIO.cleanup()
                            subprocess.run(["shutdown", "-h", "now"])
                            sys.exit(0)
                        time.sleep(POLL_INTERVAL)
                    last_press_time = time.monotonic()
                    # Short press — toggle simulation
                    toggle_sim()
                    last_limit_check = float("-inf")

            # --- LED handling ---
            now = time.monotonic()
            if is_sim_running():
                was_running = True
                if now - blink_timer > LED_BLINK_INTERVAL / 2:
                    blink_timer = now
                    blink_state = not blink_state
                    led_set(blink_state)
            else:
                window = limits.window()
                if (was_running or window != last_window or
                        now - last_limit_check >= LIMIT_CHECK_INTERVAL):
                    last_limit_check = now
                    last_window = window
                    try:
                        reason = limits.blocked_reason()
                    except (OSError, ValueError) as e:
                        reason = "cannot read simulation limits: %s" % e
                    if reason != blocked_reason and reason:
                        print("Simulation blocked: %s" % reason, flush=True)
                    blocked_reason = reason
                was_running = False
                led_set(limit_led_on(now) if blocked_reason else False)

            time.sleep(POLL_INTERVAL)
    finally:
        cleanup()


if __name__ == "__main__":
    main()
