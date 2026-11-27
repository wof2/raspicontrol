"""Generate bounded mouse activity from a validated behavior profile."""

import math
import random
from collections import deque

from profiling.behavior_profile import ACTION_TYPES, PROFILE_VERSION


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
        self.recent_templates = deque(maxlen=8)
        self.no_fitting_template_reported = False
        self.no_fitting_template_count = 0

    def _weighted(self, choices, weights):
        if not sum(weights):
            raise ValueError("profile contains no selectable actions")
        return self.rng.choices(choices, weights=weights, k=1)[0]

    def _send(self, buttons, dx, dy, wheel):
        if self.sim.send_mouse(buttons, dx, dy, wheel) is False:
            raise RuntimeError("mouse report was not sent after D-Bus failure")

    def _move(self):
        if self.profile["version"] == PROFILE_VERSION:
            self._move_from_template()
        else:
            self._move_statistically()

    def _template_candidate(self, template, varied):
        sim = self.sim
        scale = self.rng.uniform(0.97, 1.03) if varied else 1.0
        rotation = self.rng.uniform(-math.radians(2), math.radians(2)) if varied else 0.0
        bend = self.rng.uniform(-0.015, 0.015) if varied else 0.0
        duration_scale = self.rng.uniform(0.9, 1.1) if varied else 1.0
        time_warp = self.rng.uniform(-0.1, 0.1) if varied else 0.0
        cosine, sine = math.cos(rotation), math.sin(rotation)
        points = template["points"]
        end_x, end_y = points[-1]
        rotated_x = scale * (end_x * cosine - end_y * sine)
        rotated_y = scale * (end_x * sine + end_y * cosine)
        result = []
        for i, (x, y) in enumerate(points):
            progress = i / (len(points) - 1)
            arc = bend * math.sin(math.pi * progress) ** 2
            px = round(sim.x + scale * (x * cosine - y * sine) - rotated_y * arc)
            py = round(sim.y + scale * (x * sine + y * cosine) + rotated_x * arc)
            if not (sim.rect_left <= px <= sim.rect_right and
                    sim.rect_top <= py <= sim.rect_bottom):
                return None
            elapsed = template["duration"] * duration_scale * (
                progress + time_warp * progress * (1 - progress))
            result.append((elapsed, px, py))
        if all((px, py) == (sim.x, sim.y) for _, px, py in result):
            return None
        return result

    def _move_from_template(self):
        sim = self.sim
        templates = self.profile["templates"]
        recent = set(self.recent_templates)
        groups = ([i for i in range(len(templates)) if i not in recent],
                  [i for i in range(len(templates)) if i in recent])
        for group in groups:
            self.rng.shuffle(group)
            for index in group:
                sim.check_running()
                candidate = self._template_candidate(templates[index], True)
                if candidate is None:
                    candidate = self._template_candidate(templates[index], False)
                if candidate is not None:
                    self._replay_template(candidate)
                    self.recent_templates.append(index)
                    self.no_fitting_template_reported = False
                    sim.stats_moves += 1
                    return
        if not self.no_fitting_template_reported:
            print("No recorded movement template fits the current Pi-side position; "
                  "record more varied movements or use a larger area.")
            self.no_fitting_template_reported = True
        self.no_fitting_template_count += 1
        sim.wait(0.05)

    def _replay_template(self, candidate):
        sim = self.sim
        previous_time = candidate[0][0]
        for elapsed, target_x, target_y in candidate[1:]:
            dx, dy = target_x - sim.x, target_y - sim.y
            pieces = max(1, math.ceil(abs(dx) / 127), math.ceil(abs(dy) / 127))
            delay = (elapsed - previous_time) / pieces
            sent_x = sent_y = 0
            for piece in range(1, pieces + 1):
                next_x = round(dx * piece / pieces)
                next_y = round(dy * piece / pieces)
                sx, sy = next_x - sent_x, next_y - sent_y
                sim.wait(delay)
                if sx or sy:
                    self._send(0, sx, sy, 0)
                    sim.x += sx
                    sim.y += sy
                sent_x, sent_y = next_x, next_y
            previous_time = elapsed

    def _move_statistically(self):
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
