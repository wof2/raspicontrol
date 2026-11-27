#!/usr/bin/python3
"""
GPIO button + LED control for raspicontrol simulation.

Button: GPIO 17 (pin 11) to GND (pin 9), internal pull-up, active low.
LEDs:   Built-in ACT (green) and PWR (red) via sysfs.

Short press: toggle mouse simulation service (raspicontrol-sim).
Long press (5s+): shutdown Raspberry Pi.
The HID server (raspicontrol) stays running independently.

LED states:
  - Quick blink  = simulation active
  - Three flashes on both LEDs = simulation blocked by a limit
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
POWER_LED_PATH = "/sys/class/leds/PWR"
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


class PowerLed:
    """Temporarily use the power LED while simulation is blocked."""

    def __init__(self, path=POWER_LED_PATH):
        self.path = path
        self.original_trigger = None
        self.original_brightness = None
        self.last_state = None
        self.failed = False

    def show(self, on):
        if self.failed:
            return
        try:
            if self.original_trigger is None:
                with open(self.path + "/trigger", encoding="utf-8") as file:
                    triggers = file.read().split()
                active = [value[1:-1] for value in triggers
                          if value.startswith("[") and value.endswith("]")]
                if len(active) != 1:
                    raise ValueError("cannot determine active power LED trigger")
                with open(self.path + "/brightness", encoding="utf-8") as file:
                    brightness = file.read().strip()
                self.original_trigger = active[0]
                self.original_brightness = brightness
                with open(self.path + "/trigger", "w", encoding="utf-8") as file:
                    file.write("none")
            if on != self.last_state:
                with open(self.path + "/brightness", "w", encoding="utf-8") as file:
                    file.write("1" if on else "0")
                self.last_state = on
        except (OSError, ValueError) as error:
            print("Cannot control power LED: %s" % error, file=sys.stderr, flush=True)
            self.restore()
            self.failed = True

    def restore(self):
        if self.original_trigger is not None:
            try:
                with open(self.path + "/trigger", "w", encoding="utf-8") as file:
                    file.write(self.original_trigger)
                if self.original_trigger == "none":
                    with open(self.path + "/brightness", "w", encoding="utf-8") as file:
                        file.write(self.original_brightness)
            except OSError as error:
                print("Cannot restore power LED: %s" % error, file=sys.stderr, flush=True)
                return
        self.original_trigger = None
        self.original_brightness = None
        self.last_state = None
        self.failed = False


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
    """Three short flashes every two seconds."""
    phase = now % 2.0
    return phase < 0.1 or 0.2 <= phase < 0.3 or 0.4 <= phase < 0.5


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
    power_led = PowerLed()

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
                    power_led.restore()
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
                power_led.restore()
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
                if blocked_reason:
                    on = limit_led_on(now)
                    led_set(on)
                    power_led.show(on)
                else:
                    power_led.restore()
                    led_set(False)

            time.sleep(POLL_INTERVAL)
    finally:
        power_led.restore()
        cleanup()


if __name__ == "__main__":
    main()
