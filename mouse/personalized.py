"""Generate bounded mouse activity from a validated behavior profile."""

import math
import random
from collections import deque

from profiling.behavior_profile import ACTION_TYPES


DEFAULT_PAUSE_MEAN = 5.0
DEFAULT_PAUSE_STDDEV = 2.0
CENTERING_EDGE_RATIO = 0.7


def validate_pause_parameters(mean, stddev):
    if not math.isfinite(mean) or not 0 < mean <= 86400:
        raise ValueError("simulation pause_mean_seconds must be greater than 0 and at most 86400")
    if not math.isfinite(stddev) or not 0 <= stddev <= 86400:
        raise ValueError("simulation pause_stddev_seconds must be between 0 and 86400")


def sample_quantiles(values, rng=random):
    position = rng.random() * (len(values) - 1)
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def _segment_positions(start_x, start_y, end_x, end_y):
    dx, dy = end_x - start_x, end_y - start_y
    pieces = max(1, math.ceil(abs(dx) / 127), math.ceil(abs(dy) / 127))
    for piece in range(1, pieces + 1):
        yield (start_x + round(dx * piece / pieces), start_y + round(dy * piece / pieces))


class PersonalizedSimulation:
    def __init__(self, simulator, profile, left_button, rng=random,
                 pause_mean=DEFAULT_PAUSE_MEAN, pause_stddev=DEFAULT_PAUSE_STDDEV):
        validate_pause_parameters(pause_mean, pause_stddev)
        self.sim = simulator
        self.profile = profile
        self.left_button = left_button
        self.rng = rng
        self.pause_mean = pause_mean
        self.pause_stddev = pause_stddev
        self.previous = None
        self.recent_templates = deque(maxlen=8)
        self.no_fitting_template_reported = False
        self.no_fitting_template_count = 0
        self.recovery_fallback_count = 0

    def _weighted(self, choices, weights):
        if not sum(weights):
            raise ValueError("profile contains no selectable actions")
        return self.rng.choices(choices, weights=weights, k=1)[0]

    def _send(self, buttons, dx, dy, wheel):
        if self.sim.send_mouse(buttons, dx, dy, wheel) is False:
            raise RuntimeError("mouse report was not sent after D-Bus failure")

    def _move(self):
        self._move_from_template()

    def _balanced_directions(self):
        sim = self.sim

        def direction(position, lower, upper):
            probability_positive = (upper - position) / (upper - lower)
            return 1 if self.rng.random() < probability_positive else -1

        return (direction(sim.x, sim.rect_left, sim.rect_right),
                direction(sim.y, sim.rect_top, sim.rect_bottom))

    def _outside(self, x, y):
        sim = self.sim
        return not (sim.rect_left <= x <= sim.rect_right and
                    sim.rect_top <= y <= sim.rect_bottom)

    def _window_distance_squared(self, x, y):
        sim = self.sim
        dx = max(sim.rect_left - x, 0, x - sim.rect_right)
        dy = max(sim.rect_top - y, 0, y - sim.rect_bottom)
        return dx * dx + dy * dy

    def _center_distance_squared(self, x, y):
        sim = self.sim
        cx = (sim.rect_left + sim.rect_right) / 2
        cy = (sim.rect_top + sim.rect_bottom) / 2
        return (x - cx) ** 2 + (y - cy) ** 2

    def _near_edge(self):
        sim = self.sim
        cx = (sim.rect_left + sim.rect_right) / 2
        cy = (sim.rect_top + sim.rect_bottom) / 2
        return (abs(sim.x - cx) >= CENTERING_EDGE_RATIO * (sim.rect_right - sim.rect_left) / 2 or
                abs(sim.y - cy) >= CENTERING_EDGE_RATIO * (sim.rect_bottom - sim.rect_top) / 2)

    def _template_candidate(self, template, varied, directions=None, flip_x=False, flip_y=False,
                            allow_recovery=False):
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
        mirror_x = -1 if directions and rotated_x * directions[0] < 0 else 1
        mirror_y = -1 if directions and rotated_y * directions[1] < 0 else 1
        if flip_x:
            mirror_x *= -1
        if flip_y:
            mirror_y *= -1
        result = []
        entered_window = not self._outside(sim.x, sim.y)
        previous_x, previous_y = sim.x, sim.y
        for i, (x, y) in enumerate(points):
            progress = i / (len(points) - 1)
            arc = bend * math.sin(math.pi * progress) ** 2
            px = round(sim.x + mirror_x * (scale * (x * cosine - y * sine) - rotated_y * arc))
            py = round(sim.y + mirror_y * (scale * (x * sine + y * cosine) + rotated_x * arc))
            steps = (_segment_positions(previous_x, previous_y, px, py)
                     if allow_recovery else ((px, py),))
            for step_x, step_y in steps:
                outside = self._outside(step_x, step_y)
                if outside:
                    if (not allow_recovery or entered_window or
                            not (min(sim.rect_left, sim.x) <= step_x <= max(sim.rect_right, sim.x) and
                                 min(sim.rect_top, sim.y) <= step_y <= max(sim.rect_bottom, sim.y))):
                        return None
                else:
                    entered_window = True
            elapsed = template["duration"] * duration_scale * (
                progress + time_warp * progress * (1 - progress))
            result.append((elapsed, px, py))
            previous_x, previous_y = px, py
        if all((px, py) == (sim.x, sim.y) for _, px, py in result):
            return None
        return result

    def _centering_candidate(self, groups, outside):
        sim = self.sim
        best = None
        best_distance = self._center_distance_squared(sim.x, sim.y)
        initial_window_distance = self._window_distance_squared(sim.x, sim.y)
        for group in groups:
            for index in group:
                for flip_x, flip_y in ((False, False), (True, False),
                                       (False, True), (True, True)):
                    for varied in (True, False):
                        sim.check_running()
                        candidate = self._template_candidate(
                            self.profile["templates"][index], varied,
                            flip_x=flip_x, flip_y=flip_y, allow_recovery=outside)
                        if candidate is None:
                            continue
                        _, x, y = candidate[-1]
                        distance = self._center_distance_squared(x, y)
                        if (distance < best_distance and
                                (not outside or
                                 self._window_distance_squared(x, y) < initial_window_distance)):
                            best = index, candidate
                            best_distance = distance
                            if distance == 0:
                                return best
        return best

    def _corrective_candidate(self):
        sim = self.sim
        center_x = round((sim.rect_left + sim.rect_right) / 2)
        center_y = round((sim.rect_top + sim.rect_bottom) / 2)
        dx = max(-127, min(127, center_x - sim.x))
        dy = max(-127, min(127, center_y - sim.y))
        return [(0, sim.x, sim.y), (0.25, sim.x + dx, sim.y + dy)]

    def _move_from_template(self):
        sim = self.sim
        templates = self.profile["templates"]
        recent = set(self.recent_templates)
        groups = ([i for i in range(len(templates)) if i not in recent],
                  [i for i in range(len(templates)) if i in recent])
        for group in groups:
            self.rng.shuffle(group)
        outside = self._outside(sim.x, sim.y)
        if outside or self._near_edge():
            selected = self._centering_candidate(groups, outside)
            if selected is not None:
                index, candidate = selected
                self._replay_template(candidate)
                self.recent_templates.append(index)
                self.no_fitting_template_reported = False
                sim.stats_moves += 1
                return
            if outside:
                if not self.no_fitting_template_reported:
                    print("No recorded movement can recover the Pi-side position; "
                          "sending a corrective movement toward the center.")
                    self.no_fitting_template_reported = True
                self._replay_template(self._corrective_candidate())
                self.recovery_fallback_count += 1
                sim.stats_moves += 1
                return
        directions = self._balanced_directions()
        for flip_x, flip_y in ((False, False), (True, False), (False, True), (True, True)):
            for group in groups:
                for index in group:
                    sim.check_running()
                    candidate = self._template_candidate(
                        templates[index], True, directions, flip_x, flip_y)
                    if candidate is None:
                        candidate = self._template_candidate(
                            templates[index], False, directions, flip_x, flip_y)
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
            for next_x, next_y in _segment_positions(sim.x, sim.y, target_x, target_y):
                sx, sy = next_x - sim.x, next_y - sim.y
                sim.wait(delay)
                if sx or sy:
                    self._send(0, sx, sy, 0)
                    sim.x, sim.y = next_x, next_y
            previous_time = elapsed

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
        action = ("move" if self._outside(self.sim.x, self.sim.y) else
                  self._weighted(ACTION_TYPES, [row[kind] for kind in ACTION_TYPES]))
        pause = self.rng.normalvariate(self.pause_mean, self.pause_stddev)
        while pause < 0:
            pause = self.rng.normalvariate(self.pause_mean, self.pause_stddev)
        self.sim.wait(pause)
        if action == "move":
            self._move()
        elif action == "click":
            self._click()
        else:
            self._scroll()
        self.previous = action
        self.sim.log_stats()
