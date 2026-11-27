"""Analyze local mouse recordings and produce portable statistical profiles."""

import json
import math
import os
from collections import Counter


PROFILE_VERSION = 1
ACTION_TYPES = ("move", "click", "scroll")
MOVE_GAP = 0.15
SCREEN_WIDTH = 1920
SCREEN_HEIGHT = 1080


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def logical_area(width, height):
    if type(width) is not int or type(height) is not int or width < 2 or height < 2:
        raise ValueError("area dimensions must be integers of at least 2")
    return min(SCREEN_WIDTH, 2 * (width // 2)), min(SCREEN_HEIGHT, 2 * (height // 2))


def read_session(path):
    """Read and validate a versioned mouse-only JSONL recording."""
    header_seen = False
    last_time = 0.0
    with open(path, encoding="utf-8") as file:
        for line_number, line in enumerate(file, 1):
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError("%s:%d: invalid JSON" % (path, line_number)) from exc
            if line_number == 1:
                if (not isinstance(item, dict) or item.get("type") != "header" or
                        item.get("version") != 1 or item.get("time_unit") != "seconds" or
                        item.get("motion_unit") != "raw_counts"):
                    raise ValueError("%s: unsupported recording header" % path)
                header_seen = True
                continue
            if not isinstance(item, dict) or item.get("type") != "mouse":
                raise ValueError("%s:%d: invalid event" % (path, line_number))
            t = item.get("t")
            if not _number(t) or t < last_time:
                raise ValueError("%s:%d: invalid or out-of-order time" % (path, line_number))
            for name, low, high in (("dx", -2147483648, 2147483647),
                                    ("dy", -2147483648, 2147483647),
                                    ("buttons", 0, 65535), ("wheel", -32768, 32767)):
                if type(item.get(name)) is not int or not low <= item[name] <= high:
                    raise ValueError("%s:%d: invalid %s" % (path, line_number, name))
            last_time = t
            yield item
    if not header_seen:
        raise ValueError("%s: empty recording" % path)


def _move_action(points):
    x = y = length = 0
    coordinates = [(0, 0)]
    for event in points:
        x += event["dx"]
        y += event["dy"]
        length += math.hypot(event["dx"], event["dy"])
        coordinates.append((x, y))
    distance = math.hypot(x, y)
    if not distance:
        return None
    offsets = [(x * py - y * px) / (distance * distance) for px, py in coordinates]
    curve = max(offsets, key=abs)
    overshoot = max(0.0, max((x * px + y * py) / (distance * distance)
                             for px, py in coordinates) - 1.0)
    intervals = [b["t"] - a["t"] for a, b in zip(points, points[1:])
                 if b["t"] > a["t"]]
    duration = points[-1]["t"] - points[0]["t"]
    speeds = [(math.hypot(b["dx"], b["dy"]) / (b["t"] - a["t"]), b["t"])
              for a, b in zip(points, points[1:]) if b["t"] > a["t"]]
    peak_time = ((max(speeds)[1] - points[0]["t"]) / duration
                 if speeds and duration else 0.5)
    return {"kind": "move", "start": points[0]["t"], "end": points[-1]["t"],
            "distance": distance, "angle": math.atan2(y, x),
            "span_x": max(p[0] for p in coordinates) - min(p[0] for p in coordinates),
            "span_y": max(p[1] for p in coordinates) - min(p[1] for p in coordinates),
            "duration": max(0.005, duration), "peak_time": peak_time,
            "curve": max(-2.0, min(2.0, curve)), "path_ratio": length / distance,
            "overshoot": min(1.0, overshoot), "intervals": intervals}


def actions_from_events(events):
    """Segment raw events into movements, primary clicks and vertical scrolls."""
    actions = []
    points = []
    button_down = None

    def finish_move():
        if points:
            action = _move_action(points)
            if action is not None:
                actions.append(action)
            points.clear()

    for event in events:
        t = event["t"]
        if points and t - points[-1]["t"] > MOVE_GAP:
            finish_move()
        if event["dx"] or event["dy"]:
            points.append(event)
        if event["buttons"] & 0x0003 or event["wheel"]:
            finish_move()
        if event["buttons"] & 0x0001:
            button_down = t
        if event["buttons"] & 0x0002 and button_down is not None:
            actions.append({"kind": "click", "start": button_down, "end": t,
                            "duration": t - button_down})
            button_down = None
        if event["wheel"]:
            actions.append({"kind": "scroll", "start": t, "end": t,
                            "ticks": event["wheel"] / 120.0})
    finish_move()
    return sorted(actions, key=lambda action: action["start"])


def quantiles(values):
    values = sorted(values)
    if not values:
        raise ValueError("cannot calculate quantiles without observations")
    result = []
    for i in range(11):
        position = i * (len(values) - 1) / 10
        low = int(position)
        high = min(low + 1, len(values) - 1)
        result.append(values[low] + (values[high] - values[low]) * (position - low))
    return result


def build_profile(sessions, area_width=600, area_height=300):
    """Fit compact distributions without copying individual raw trajectories."""
    area_width, area_height = logical_area(area_width, area_height)
    movements = []
    clicks = []
    scrolls = []
    pauses = []
    transitions = {kind: Counter() for kind in ACTION_TYPES}
    counts = Counter()
    session_count = 0
    excluded = 0
    for events in sessions:
        session_count += 1
        actions = actions_from_events(events)
        previous = None
        for action in actions:
            kind = action["kind"]
            if (kind == "move" and
                    (action["span_x"] > area_width or action["span_y"] > area_height)):
                excluded += 1
                previous = None
                continue
            counts[kind] += 1
            if previous is not None:
                transitions[previous["kind"]][kind] += 1
                pauses.append(max(0.0, action["start"] - previous["end"]))
            if kind == "move":
                movements.append(action)
            elif kind == "click":
                clicks.append(action["duration"])
            else:
                scrolls.append(action["ticks"])
            previous = action
    if len(movements) < 10 or sum(counts.values()) < 20:
        raise ValueError("insufficient recording data after excluding %d oversized movements: "
                         "need at least 10 movements and 20 actions" % excluded)

    distance_q = quantiles([a["distance"] for a in movements])
    threshold = distance_q[5]
    durations = [[], []]
    for movement in movements:
        durations[movement["distance"] > threshold].append(movement["duration"])
    if not durations[1]:
        durations[1] = durations[0][:]
    angles = [0] * 16
    for action in movements:
        index = min(15, int((action["angle"] + math.pi) / (2 * math.pi) * 16))
        angles[index] += 1
    intervals = [interval for a in movements for interval in a["intervals"]]
    profile = {
        "version": PROFILE_VERSION,
        "kind": "raspicontrol-mouse-profile",
        "units": "raw_counts",
        "area": {"width": area_width, "height": area_height},
        "sample_counts": {"sessions": session_count, "actions": sum(counts.values()),
                          "movements": len(movements), "excluded_oversized_movements": excluded},
        "action_counts": {kind: counts[kind] for kind in ACTION_TYPES},
        "transitions": {kind: {target: transitions[kind][target] for target in ACTION_TYPES}
                        for kind in ACTION_TYPES},
        "movement": {
            "distance": distance_q,
            "distance_split": threshold,
            "duration_short": quantiles(durations[0]),
            "duration_long": quantiles(durations[1]),
            "curve": quantiles([a["curve"] for a in movements]),
            "peak_time": quantiles([a["peak_time"] for a in movements]),
            "overshoot": quantiles([a["overshoot"] for a in movements]),
            "interval": quantiles(intervals or [0.015]),
            "angles": angles,
        },
        "pause": quantiles(pauses or [0.0]),
        "click_duration": quantiles(clicks) if clicks else [],
        "scroll_ticks": quantiles(scrolls) if scrolls else [],
    }
    validate_profile(profile)
    return profile


def validate_profile(profile):
    if (not isinstance(profile, dict) or profile.get("version") != PROFILE_VERSION or
            profile.get("kind") != "raspicontrol-mouse-profile" or
            profile.get("units") != "raw_counts"):
        raise ValueError("unsupported mouse profile")
    counts = profile.get("action_counts")
    transitions = profile.get("transitions")
    movement = profile.get("movement")
    samples = profile.get("sample_counts")
    area = profile.get("area")
    if (not isinstance(area, dict) or type(area.get("width")) is not int or
            type(area.get("height")) is not int or
            not 2 <= area["width"] <= SCREEN_WIDTH or not 2 <= area["height"] <= SCREEN_HEIGHT):
        raise ValueError("invalid profile area")
    if not isinstance(samples, dict) or any(
            type(samples.get(key)) is not int or samples[key] < minimum
            for key, minimum in (("sessions", 1), ("actions", 20), ("movements", 10),
                                 ("excluded_oversized_movements", 0))):
        raise ValueError("profile has insufficient samples")
    if not isinstance(counts, dict) or any(type(counts.get(k)) is not int or counts[k] < 0
                                           for k in ACTION_TYPES) or counts["move"] < 10:
        raise ValueError("invalid action counts")
    if samples["movements"] != counts["move"] or samples["actions"] != sum(counts.values()):
        raise ValueError("profile sample counts do not match actions")
    if not isinstance(transitions, dict):
        raise ValueError("invalid action transitions")
    for kind in ACTION_TYPES:
        row = transitions.get(kind)
        if not isinstance(row, dict) or any(type(row.get(k)) is not int or row[k] < 0
                                            for k in ACTION_TYPES):
            raise ValueError("invalid action transitions")
        if any(row[k] and not counts[k] for k in ACTION_TYPES):
            raise ValueError("profile transitions reference unavailable actions")
    if not isinstance(movement, dict):
        raise ValueError("invalid movement profile")

    def check_quantiles(values, name, minimum, maximum, optional=False):
        if optional and values == []:
            return
        if (not isinstance(values, list) or len(values) != 11 or
                any(not _number(v) or not minimum <= v <= maximum for v in values) or
                values != sorted(values)):
            raise ValueError("invalid profile quantiles: %s" % name)

    check_quantiles(movement.get("distance"), "distance", 0, 1e7)
    check_quantiles(movement.get("duration_short"), "duration_short", 0, 86400)
    check_quantiles(movement.get("duration_long"), "duration_long", 0, 86400)
    check_quantiles(movement.get("curve"), "curve", -2, 2)
    check_quantiles(movement.get("peak_time"), "peak_time", 0, 1)
    check_quantiles(movement.get("overshoot"), "overshoot", 0, 1)
    check_quantiles(movement.get("interval"), "interval", 0, 86400)
    check_quantiles(profile.get("pause"), "pause", 0, 86400)
    check_quantiles(profile.get("click_duration"), "click_duration", 0, 86400,
                    optional=counts["click"] == 0)
    check_quantiles(profile.get("scroll_ticks"), "scroll_ticks", -1000, 1000,
                    optional=counts["scroll"] == 0)
    if not _number(movement.get("distance_split")) or movement["distance_split"] < 0:
        raise ValueError("invalid movement distance split")
    angles = movement.get("angles")
    if (not isinstance(angles, list) or len(angles) != 16 or
            any(type(value) is not int or value < 0 for value in angles) or not sum(angles)):
        raise ValueError("invalid movement angles")
    return profile


def load_profile(path):
    with open(path, encoding="utf-8") as file:
        return validate_profile(json.load(file))


def write_profile(profile, path):
    validate_profile(profile)
    with open(path, "x", encoding="utf-8") as file:
        json.dump(profile, file, indent=2, allow_nan=False)
        file.write("\n")


def unique_paths(paths):
    resolved = [os.path.realpath(path) for path in paths]
    if len(resolved) != len(set(resolved)):
        raise ValueError("the same recording was supplied more than once")
    return resolved
