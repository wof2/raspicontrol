#!/usr/bin/python3
"""
Human-like mouse activity simulator.

Connects to the HID server via D-Bus and generates realistic mouse
movements, clicks, and scrolling to keep a Windows machine active.
Designed to run for hours with varied, non-repetitive patterns.

Movement is tracked within a configurable Pi-side rectangle (set in
config.ini), centered on an assumed screen center. The real host cursor
can diverge because only relative input is sent. Legacy movements slow
near edges and steer back toward center.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if __name__ == "__main__":
    # Import the simulator inside the lifecycle wrapper so startup failures are logged.
    from simulation_lifecycle import run_logged

    def run_simulation():
        from mouse.mouse_simulate import main
        return main()

    run_logged(run_simulation)
    sys.exit(0)

import configparser
import dbus
import dbus.mainloop.glib
import time
import random
import math
import signal
from datetime import datetime
import json

from simulation_limits import LimitReached, SimulationLimits
from simulation_lifecycle import STATE_DIR
from profiling.behavior_profile import SCREEN_HEIGHT, SCREEN_WIDTH, load_profile, logical_area
from mouse.personalized import (DEFAULT_PAUSE_MEAN, DEFAULT_PAUSE_STDDEV,
                                PersonalizedSimulation, validate_pause_parameters)

# Screen hard bounds
SCREEN_W = SCREEN_WIDTH
SCREEN_H = SCREEN_HEIGHT

# Movement step delay
STEP_DELAY = 0.015  # 15ms between incremental moves

# D-Bus retry
DBUS_RETRY_INTERVAL = 5

# Load config
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.ini")
config = configparser.ConfigParser()
config.read(CONFIG_PATH)

AREA_W = config.getint("simulation", "area_width", fallback=600)
AREA_H = config.getint("simulation", "area_height", fallback=300)
SWAP_BUTTONS = config.getboolean("mouse", "swap_buttons", fallback=False)
LEFT_BUTTON = 2 if SWAP_BUTTONS else 1
ALGORITHM = config.get("simulation", "algorithm", fallback="legacy").strip().lower()
PROFILE_PATH = config.get("simulation", "profile_path", fallback="").strip()

STATS_FILE = os.path.join(STATE_DIR, "raspicontrol-sim-stats.json")


class SimulationStopped(Exception):
    pass


class MouseSim:
    def __init__(self, limits):
        # Initial position = screen center
        self.x = SCREEN_W // 2
        self.y = SCREEN_H // 2

        # Rectangle bounds centered at initial position, clamped to screen
        self.rect_left = max(0, self.x - AREA_W // 2)
        self.rect_right = min(SCREEN_W, self.x + AREA_W // 2)
        self.rect_top = max(0, self.y - AREA_H // 2)
        self.rect_bottom = min(SCREEN_H, self.y + AREA_H // 2)

        # Center of rectangle (for bias calculations)
        self.cx = (self.rect_left + self.rect_right) // 2
        self.cy = (self.rect_top + self.rect_bottom) // 2

        self.bus = None
        self.iface = None
        self.running = True
        self.limits = limits

        # Stats — load accumulated daily stats from file
        self.stats_session_start = time.monotonic()
        self.stats_last_log = self.stats_session_start
        self.stats_today = str(datetime.now().date())
        self._load_daily_stats()

    def check_running(self):
        if not self.running:
            raise SimulationStopped()
        self.limits.check()

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while True:
            self.check_running()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.1, self.limits.seconds_until_check()))

    def connect_dbus(self):
        """Connect to HID server D-Bus, retrying until successful."""
        while self.running:
            self.check_running()
            try:
                self.bus = dbus.SystemBus()
                service = self.bus.get_object(
                    'wof2.raspicontrol.service',
                    '/wof2/raspicontrol/service')
                self.iface = dbus.Interface(service, 'wof2.raspicontrol.service')
                print("Connected to HID server via D-Bus")
                return
            except dbus.exceptions.DBusException as e:
                print("D-Bus not ready: %s — retrying in %ds" % (e, DBUS_RETRY_INTERVAL))
                self.wait(DBUS_RETRY_INTERVAL)

    def send_mouse(self, buttons, dx, dy, dz, release=False):
        """Send a single mouse HID report."""
        if not release:
            self.check_running()
        state = [
            buttons & 0xFF,
            dx & 0xFF,
            dy & 0xFF,
            dz & 0xFF,
        ]
        try:
            self.iface.send_mouse(0, bytes(state))
        except dbus.exceptions.DBusException as e:
            if release:
                print("D-Bus button release failed: %s" % e)
                return
            print("D-Bus send failed, reconnecting...")
            self.connect_dbus()
            return False
        return True

    def _edge_ratio(self):
        """How close to the rectangle edge (0=center, 1=at edge)."""
        half_w = (self.rect_right - self.rect_left) / 2
        half_h = (self.rect_bottom - self.rect_top) / 2
        if half_w == 0 or half_h == 0:
            return 0
        rx = abs(self.x - self.cx) / half_w
        ry = abs(self.y - self.cy) / half_h
        return max(rx, ry)

    def _clamp(self, x, y):
        """Clamp position to rectangle AND screen bounds."""
        x = max(self.rect_left, min(self.rect_right, x))
        y = max(self.rect_top, min(self.rect_bottom, y))
        x = max(0, min(SCREEN_W, x))
        y = max(0, min(SCREEN_H, y))
        return x, y

    def move_to(self, tx, ty):
        """Move cursor to target position with natural multi-step motion."""
        tx, ty = self._clamp(tx, ty)

        dx_total = tx - self.x
        dy_total = ty - self.y
        start_x, start_y = self.x, self.y
        dist = math.hypot(dx_total, dy_total)
        if dist < 1:
            return

        # Fewer steps near edges = slower movement
        edge = self._edge_ratio()
        if edge > 0.85:
            steps = max(8, int(dist / random.uniform(2, 4)))
        else:
            steps = max(5, int(dist / random.uniform(3, 8)))

        for i in range(steps):
            t = (i + 1) / steps
            ease = t * t * (3 - 2 * t)  # smoothstep

            target_x = start_x + dx_total * ease
            target_y = start_y + dy_total * ease

            if i == 0:
                prev_x, prev_y = float(start_x), float(start_y)
            else:
                t_prev = i / steps
                ease_prev = t_prev * t_prev * (3 - 2 * t_prev)
                prev_x = start_x + dx_total * ease_prev
                prev_y = start_y + dy_total * ease_prev

            step_dx = target_x - prev_x
            step_dy = target_y - prev_y

            jitter = random.gauss(0, 0.5)
            sdx = int(round(step_dx + jitter))
            sdy = int(round(step_dy + jitter))

            sdx = max(-127, min(127, sdx))
            sdy = max(-127, min(127, sdy))
            next_x, next_y = self._clamp(self.x + sdx, self.y + sdy)
            sdx, sdy = next_x - self.x, next_y - self.y

            if sdx != 0 or sdy != 0:
                if self.send_mouse(0, sdx, sdy, 0) is not False:
                    self.x, self.y = next_x, next_y
                delay = STEP_DELAY + random.uniform(-0.005, 0.005)
                if edge > 0.85:
                    delay *= 1.5  # slower near edge
                self.wait(delay)

        self.stats_moves += 1

    def click(self):
        """Perform a left click."""
        self.send_mouse(LEFT_BUTTON, 0, 0, 0)   # left button down
        try:
            self.wait(random.uniform(0.05, 0.12))
        finally:
            self.send_mouse(0, 0, 0, 0, release=True)
        self.stats_clicks += 1

    def scroll(self, ticks, direction=-1):
        """Scroll with natural per-tick delays. direction: -1=down, 1=up."""
        for _ in range(ticks):
            self.send_mouse(0, 0, 0, direction & 0xFF)
            self.wait(random.uniform(0.1, 0.4))
        self.stats_scrolls += 1

    def _load_daily_stats(self):
        """Load accumulated stats for today from file, or start fresh."""
        try:
            with open(STATS_FILE, "r", encoding="utf-8") as file:
                data = json.load(file)
            if data.get("date") == self.stats_today:
                self.stats_moves = data.get("moves", 0)
                self.stats_clicks = data.get("clicks", 0)
                self.stats_scrolls = data.get("scrolls", 0)
                self.stats_uptime = data.get("uptime", 0)
                print("Resumed daily stats: moves=%d clicks=%d scrolls=%d uptime=%ds" % (
                    self.stats_moves, self.stats_clicks, self.stats_scrolls, self.stats_uptime))
                return
        except FileNotFoundError:
            pass
        except (OSError, json.JSONDecodeError, KeyError) as error:
            print("Cannot read simulation stats: %s" % error, file=sys.stderr, flush=True)
        self.stats_moves = 0
        self.stats_clicks = 0
        self.stats_scrolls = 0
        self.stats_uptime = 0

    def _save_daily_stats(self):
        """Save accumulated stats to file."""
        session_secs = int(time.monotonic() - self.stats_session_start)
        data = {
            "date": self.stats_today,
            "moves": self.stats_moves,
            "clicks": self.stats_clicks,
            "scrolls": self.stats_scrolls,
            "uptime": self.stats_uptime + session_secs,
        }
        try:
            with open(STATS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except OSError as error:
            print("Cannot write simulation stats %s: %s" % (STATS_FILE, error),
                  file=sys.stderr, flush=True)

    def _total_uptime(self):
        """Total uptime today: previous sessions + current session."""
        return self.stats_uptime + int(time.monotonic() - self.stats_session_start)

    def log_stats(self):
        """Print stats if a minute has passed since last log. Daily summary at midnight."""
        now = time.monotonic()
        today = str(datetime.now().date())

        # Daily summary at midnight
        if today != self.stats_today:
            uptime = self._total_uptime()
            hours = uptime // 3600
            mins = (uptime % 3600) // 60
            print("=== DAILY SUMMARY %s === uptime=%dh%02dm moves=%d clicks=%d scrolls=%d" % (
                self.stats_today, hours, mins,
                self.stats_moves, self.stats_clicks, self.stats_scrolls))
            # Reset for new day
            self.stats_today = today
            self.stats_moves = 0
            self.stats_clicks = 0
            self.stats_scrolls = 0
            self.stats_uptime = 0
            self.stats_session_start = now

        if now - self.stats_last_log >= 60:
            self.stats_last_log = now
            uptime = self._total_uptime()
            mins = uptime // 60
            secs = uptime % 60
            print("[%dm%02ds] moves=%d clicks=%d scrolls=%d pos=(%d,%d)" % (
                mins, secs, self.stats_moves, self.stats_clicks,
                self.stats_scrolls, self.x, self.y))
            self._save_daily_stats()

    def random_target(self):
        """Generate a random target within rectangle, biased toward center near edges."""
        edge = self._edge_ratio()

        if edge > 0.7:
            # Near edge — steer toward center with random deviation
            bias = 0.4 + random.uniform(0, 0.4)  # pull 40-80% toward center
            tx = self.x + (self.cx - self.x) * bias + int(random.gauss(0, 30))
            ty = self.y + (self.cy - self.y) * bias + int(random.gauss(0, 20))
        elif random.random() < 0.15:
            # Occasional larger jump within rectangle
            tx = random.randint(self.rect_left + 20, self.rect_right - 20)
            ty = random.randint(self.rect_top + 20, self.rect_bottom - 20)
        else:
            # Small-medium move near current position
            tx = self.x + int(random.gauss(0, 60))
            ty = self.y + int(random.gauss(0, 40))

        tx, ty = self._clamp(tx, ty)
        return int(tx), int(ty)

    def random_pause(self):
        """Wait a human-like duration between actions."""
        r = random.random()
        if r < 0.60:
            self.wait(random.uniform(0.5, 3.0))
        elif r < 0.90:
            self.wait(random.uniform(3.0, 10.0))
        else:
            self.wait(random.uniform(15.0, 60.0))

    def read_action(self):
        """Single action while 'reading' a page: move, click, or scroll down."""
        r = random.random()

        if r < 0.40:
            tx, ty = self.random_target()
            self.move_to(tx, ty)

        elif r < 0.55:
            tx, ty = self.random_target()
            self.move_to(tx, ty)
            self.wait(random.uniform(0.1, 0.3))
            self.click()

        else:
            ticks = random.randint(1, 4)
            self.scroll(ticks, direction=-1)

    def scroll_to_top(self):
        """Fast scroll back to top of page."""
        total_ticks = random.randint(15, 40)
        print("Scrolling to top (%d ticks)" % total_ticks)
        remaining = total_ticks
        while remaining > 0 and self.running:
            burst = min(remaining, random.randint(3, 8))
            self.scroll(burst, direction=1)
            remaining -= burst
            if remaining > 0:
                self.wait(random.uniform(0.1, 0.3))

    def read_page(self):
        """Simulate reading one page: many actions scrolling down, then scroll to top."""
        actions = random.randint(15, 40)
        print("Reading page (%d actions)" % actions)
        for _ in range(actions):
            if not self.running:
                return
            self.read_action()
            self.log_stats()
            self.random_pause()

        # Pause before scrolling back to top
        self.wait(random.uniform(1.0, 3.0))
        self.scroll_to_top()

    def run(self):
        """Main simulation loop."""
        self.connect_dbus()
        print("Simulation started (pos %d,%d, area %dx%d)" % (
            self.x, self.y, AREA_W, AREA_H))
        print("Rectangle: [%d,%d] - [%d,%d]" % (
            self.rect_left, self.rect_top, self.rect_right, self.rect_bottom))

        while self.running:
            try:
                self.read_page()
                self.log_stats()
                # Pause between "pages"
                self.wait(random.uniform(2.0, 5.0))
            except (LimitReached, SimulationStopped):
                raise
            except Exception as e:
                print("Action error: %s — reconnecting" % e)
                self.connect_dbus()


def main():
    if ALGORITHM not in ("legacy", "personalized"):
        raise ValueError("simulation algorithm must be 'legacy' or 'personalized'")
    profile = None
    if ALGORITHM == "personalized":
        area_width, area_height = logical_area(AREA_W, AREA_H)
        pause_mean = config.getfloat("simulation", "pause_mean_seconds", fallback=DEFAULT_PAUSE_MEAN)
        pause_stddev = config.getfloat("simulation", "pause_stddev_seconds",
                                       fallback=DEFAULT_PAUSE_STDDEV)
        validate_pause_parameters(pause_mean, pause_stddev)
        if not PROFILE_PATH:
            raise ValueError("simulation profile_path is required for personalized mode")
        path = os.path.expanduser(PROFILE_PATH)
        if not os.path.isabs(path):
            path = os.path.join(os.path.dirname(CONFIG_PATH), path)
        profile = load_profile(path)
        if profile["area"] != {"width": area_width, "height": area_height}:
            raise ValueError("profile area does not match the configured simulation area; refit the profile")
    limits = SimulationLimits.from_config()
    sim = None
    stop_requested = False
    stop_reason = None

    def shutdown(_sig=None, _frame=None):
        nonlocal stop_requested
        print("\nSimulation stopping...")
        stop_requested = True
        if sim is not None:
            sim.running = False

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    try:
        limits.start()
        sim = MouseSim(limits)
        if stop_requested:
            sim.running = False
        sim.check_running()
        if profile is None:
            sim.run()
        else:
            sim.connect_dbus()
            print("Personalized simulation started (Pi-side area %dx%d)" % (AREA_W, AREA_H))
            counts = profile["action_counts"]
            total = sum(counts.values())
            print("Training actions: move=%d, click=%d, scroll=%d (move %.1f%%, non-move %.1f%%); "
                  "actual choices follow action transitions" % (
                      counts["move"], counts["click"], counts["scroll"],
                      100 * counts["move"] / total,
                      100 * (counts["click"] + counts["scroll"]) / total))
            personalized = PersonalizedSimulation(sim, profile, LEFT_BUTTON,
                                                  pause_mean=pause_mean, pause_stddev=pause_stddev)
            while sim.running:
                personalized.step()
    except LimitReached as e:
        print("Simulation stopped: %s" % e)
        stop_reason = str(e)
    except SimulationStopped:
        pass
    finally:
        try:
            if sim is not None:
                sim._save_daily_stats()
        finally:
            limits.close()
    return stop_reason
