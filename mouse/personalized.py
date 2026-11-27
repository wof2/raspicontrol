"""Generate bounded mouse activity from a validated behavior profile."""

import math
import random

from profiling.behavior_profile import ACTION_TYPES


def sample_quantiles(values, rng=random):
    position = rng.random() * (len(values) - 1)
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


class PersonalizedSimulation:
    def __init__(self, simulator, profile, left_button, rng=random):
        self.sim = simulator
        self.profile = profile
        self.left_button = left_button
        self.rng = rng
        self.previous = None

    def _weighted(self, choices, weights):
        if not sum(weights):
            raise ValueError("profile contains no selectable actions")
        return self.rng.choices(choices, weights=weights, k=1)[0]

    def _send(self, buttons, dx, dy, wheel):
        if self.sim.send_mouse(buttons, dx, dy, wheel) is False:
            raise RuntimeError("mouse report was not sent after D-Bus failure")

    def _move(self):
        sim = self.sim
        movement = self.profile["movement"]
        distance = sample_quantiles(movement["distance"], self.rng)
        angle_bin = self._weighted(range(16), movement["angles"])
        angle = -math.pi + (angle_bin + self.rng.random()) * 2 * math.pi / 16
        target_x, target_y = sim._clamp(
            round(sim.x + distance * math.cos(angle)),
            round(sim.y + distance * math.sin(angle)))
        start_x, start_y = sim.x, sim.y
        dx, dy = target_x - start_x, target_y - start_y
        if not dx and not dy:
            return
        duration_key = "duration_long" if distance > movement["distance_split"] else "duration_short"
        duration = min(30.0, max(0.005, sample_quantiles(movement[duration_key], self.rng)))
        interval = min(0.05, max(0.005, sample_quantiles(movement["interval"], self.rng)))
        steps = min(2000, max(1, math.ceil(duration / interval)))
        delay = duration / steps
        curve = sample_quantiles(movement["curve"], self.rng)
        peak = max(0.05, min(0.95, sample_quantiles(movement["peak_time"], self.rng)))
        overshoot = sample_quantiles(movement["overshoot"], self.rng)
        for i in range(1, steps + 1):
            t = i / steps
            progress_time = min(1.0, t / 0.8) if overshoot else t
            if progress_time <= peak:
                eased = progress_time * progress_time / peak
            else:
                eased = 1 - (1 - progress_time) ** 2 / (1 - peak)
            if overshoot:
                if t <= 0.8:
                    eased *= 1 + overshoot
                else:
                    end_t = (t - 0.8) / 0.2
                    eased = 1 + overshoot * (1 - end_t * end_t * (3 - 2 * end_t))
            arc = 4 * t * (1 - t) * curve
            px, py = sim._clamp(round(start_x + dx * eased - dy * arc),
                                round(start_y + dy * eased + dx * arc))
            sx = max(-127, min(127, px - sim.x))
            sy = max(-127, min(127, py - sim.y))
            if sx or sy:
                self._send(0, sx, sy, 0)
                sim.x += sx
                sim.y += sy
            sim.wait(delay)
        sim.stats_moves += 1

    def _click(self):
        sim = self.sim
        duration = sample_quantiles(self.profile["click_duration"], self.rng)
        try:
            self._send(self.left_button, 0, 0, 0)
            sim.wait(duration)
        finally:
            sim.send_mouse(0, 0, 0, 0, release=True)
        sim.stats_clicks += 1

    def _scroll(self):
        ticks = sample_quantiles(self.profile["scroll_ticks"], self.rng)
        direction = 1 if ticks >= 0 else -1
        amount = max(1, min(127, round(abs(ticks))))
        self._send(0, 0, 0, direction * amount)
        self.sim.stats_scrolls += 1

    def step(self):
        counts = self.profile["action_counts"]
        row = self.profile["transitions"].get(self.previous, counts)
        if not sum(row.values()):
            row = counts
        action = self._weighted(ACTION_TYPES, [row[kind] for kind in ACTION_TYPES])
        self.sim.wait(sample_quantiles(self.profile["pause"], self.rng))
        if action == "move":
            self._move()
        elif action == "click":
            self._click()
        else:
            self._scroll()
        self.previous = action
        self.sim.log_stats()
