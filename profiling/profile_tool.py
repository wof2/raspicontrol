#!/usr/bin/env python3
"""Fit mouse profiles and compare offline simulations with held-out sessions."""

import argparse
import contextlib
import hashlib
import importlib
import io
import json
import math
import os
import random
import sys
import types
from unittest import mock

from profiling.behavior_profile import (ACTION_TYPES, actions_from_events, build_profile, logical_area,
                                       quantiles, read_session, unique_paths, write_profile)
from mouse.personalized import (DEFAULT_PAUSE_MEAN, DEFAULT_PAUSE_STDDEV,
                                PersonalizedSimulation, validate_pause_parameters)


def _digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.digest()


def _check_split(training, held_out):
    paths = unique_paths(training + held_out)
    hashes = [_digest(path) for path in paths]
    if len(hashes) != len(set(hashes)):
        raise ValueError("recordings must be distinct across training and hold-out sessions")


def _legacy_module():
    dbus = types.ModuleType("dbus")
    dbus.__path__ = []
    dbus.exceptions = types.SimpleNamespace(DBusException=type("DBusException", (Exception,), {}))
    mainloop = types.ModuleType("dbus.mainloop")
    mainloop.__path__ = []
    glib = types.ModuleType("dbus.mainloop.glib")
    mocks = {"dbus": dbus, "dbus.mainloop": mainloop, "dbus.mainloop.glib": glib}
    if os.name == "nt":
        mocks["fcntl"] = types.ModuleType("fcntl")
    with mock.patch.dict(sys.modules, mocks):
        return importlib.import_module("mouse.mouse_simulate")


def simulate(profile, algorithm, duration, seed, area_width, area_height, diagnostics=None,
             pause_mean=DEFAULT_PAUSE_MEAN, pause_stddev=DEFAULT_PAUSE_STDDEV):
    """Capture virtual raw reports without D-Bus or real sleeping."""
    if algorithm not in ("legacy", "personalized"):
        raise ValueError("simulation algorithm must be 'legacy' or 'personalized'")
    module = _legacy_module()
    sim = module.MouseSim.__new__(module.MouseSim)
    sim.x = module.SCREEN_W // 2
    sim.y = module.SCREEN_H // 2
    sim.rect_left = max(0, sim.x - area_width // 2)
    sim.rect_right = min(module.SCREEN_W, sim.x + area_width // 2)
    sim.rect_top = max(0, sim.y - area_height // 2)
    sim.rect_bottom = min(module.SCREEN_H, sim.y + area_height // 2)
    sim.cx = (sim.rect_left + sim.rect_right) // 2
    sim.cy = (sim.rect_top + sim.rect_bottom) // 2
    sim.stats_moves = sim.stats_clicks = sim.stats_scrolls = 0
    sim.running = True
    clock = [0.0]
    held_buttons = [0]
    events = []

    def wait(seconds):
        clock[0] += seconds

    def send(buttons, dx, dy, dz, release=False):
        old = held_buttons[0]
        flags = 0
        if (buttons & module.LEFT_BUTTON) and not (old & module.LEFT_BUTTON):
            flags |= 1
        if (old & module.LEFT_BUTTON) and not (buttons & module.LEFT_BUTTON):
            flags |= 2
        held_buttons[0] = buttons
        signed_dz = dz - 256 if dz > 127 else dz
        if signed_dz:
            flags |= 0x400
        events.append({"type": "mouse", "t": clock[0], "dx": dx, "dy": dy,
                       "buttons": flags, "wheel": signed_dz * 120})
        return True

    sim.wait = wait
    sim.send_mouse = send
    sim.log_stats = lambda: None
    sim.check_running = lambda: None
    state = random.getstate()
    random.seed(seed)
    try:
        personalized = PersonalizedSimulation(sim, profile, module.LEFT_BUTTON, random.Random(seed),
                                              pause_mean, pause_stddev)
        iterations = 0
        while clock[0] < duration:
            if algorithm == "legacy":
                with contextlib.redirect_stdout(io.StringIO()):
                    sim.read_page()
                sim.wait(random.uniform(2.0, 5.0))
            else:
                with contextlib.redirect_stdout(io.StringIO()):
                    personalized.step()
            iterations += 1
            if iterations > 200000:
                raise ValueError("simulation could not advance its virtual clock")
    finally:
        random.setstate(state)
    if diagnostics is not None:
        diagnostics["no_fitting_template_moves"] = personalized.no_fitting_template_count
        diagnostics["corrective_recovery_moves"] = personalized.recovery_fallback_count
    return [event for event in events if event["t"] <= duration]


def _summary(sessions):
    features = {"distance": [], "span_x": [], "span_y": [], "duration": [], "speed": [], "angle_cos": [],
                "angle_sin": [], "curve": [], "path_ratio": [], "peak_time": [],
                "overshoot": [], "direction_changes": [], "speed_variation": [],
                "pause": [], "click_duration": [], "scroll_ticks": []}
    counts = {kind: 0 for kind in ACTION_TYPES}
    transitions = {kind: {target: 0 for target in ACTION_TYPES} for kind in ACTION_TYPES}
    for events in sessions:
        actions = actions_from_events(events)
        previous = None
        for action in actions:
            kind = action["kind"]
            counts[kind] += 1
            if previous is not None:
                transitions[previous["kind"]][kind] += 1
                features["pause"].append(max(0.0, action["start"] - previous["end"]))
            if kind == "move":
                for key in ("distance", "span_x", "span_y", "duration", "curve",
                            "path_ratio", "peak_time", "overshoot", "direction_changes",
                            "speed_variation"):
                    features[key].append(action[key])
                features["speed"].append(action["distance"] / action["duration"])
                features["angle_cos"].append(math.cos(action["angle"]))
                features["angle_sin"].append(math.sin(action["angle"]))
            elif kind == "click":
                features["click_duration"].append(action["duration"])
            else:
                features["scroll_ticks"].append(action["ticks"])
            previous = action
    return features, counts, transitions


def _merge(summaries):
    features = {key: [] for key in summaries[0][0]}
    counts = {kind: 0 for kind in ACTION_TYPES}
    transitions = {kind: {target: 0 for target in ACTION_TYPES} for kind in ACTION_TYPES}
    for session_features, session_counts, session_transitions in summaries:
        for key in features:
            features[key].extend(session_features[key])
        for kind in ACTION_TYPES:
            counts[kind] += session_counts[kind]
            for target in ACTION_TYPES:
                transitions[kind][target] += session_transitions[kind][target]
    return features, counts, transitions


def _probabilities(counts):
    total = sum(counts.values())
    return {key: value / total for key, value in counts.items()} if total else None


def _total_variation(first, second):
    if first is None or second is None:
        return None
    return sum(abs(first[key] - second[key]) for key in ACTION_TYPES) / 2


def _comparison(real, simulated):
    real_features, real_counts, real_transitions = real
    sim_features, sim_counts, sim_transitions = simulated
    metrics = {}
    for key in real_features:
        baseline, candidate = real_features[key], sim_features[key]
        if not baseline or not candidate:
            metrics[key] = {"real_count": len(baseline), "simulated_count": len(candidate),
                            "status": "insufficient data"}
            continue
        reference = quantiles(baseline)
        observed = quantiles(candidate)
        scale = max(reference[9] - reference[1], abs(reference[5]), 1e-6)
        metrics[key] = {
            "real_count": len(baseline), "simulated_count": len(candidate),
            "real_q10_q50_q90": [reference[i] for i in (1, 5, 9)],
            "simulated_q10_q50_q90": [observed[i] for i in (1, 5, 9)],
            "normalized_quantile_distance": sum(abs(a - b) for a, b in zip(reference, observed))
                                             / (len(reference) * scale),
        }
    real_action_rates = _probabilities(real_counts)
    sim_action_rates = _probabilities(sim_counts)
    real_transition_rates = {kind: _probabilities(real_transitions[kind]) for kind in ACTION_TYPES}
    sim_transition_rates = {kind: _probabilities(sim_transitions[kind]) for kind in ACTION_TYPES}
    return {
        "features": metrics, "real_actions": real_counts, "simulated_actions": sim_counts,
        "real_action_rates": real_action_rates, "simulated_action_rates": sim_action_rates,
        "action_total_variation": _total_variation(real_action_rates, sim_action_rates),
        "real_transitions": real_transitions, "simulated_transitions": sim_transitions,
        "real_transition_rates": real_transition_rates, "simulated_transition_rates": sim_transition_rates,
        "transition_total_variation": {kind: _total_variation(real_transition_rates[kind],
                                                             sim_transition_rates[kind])
                                       for kind in ACTION_TYPES},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fit = commands.add_parser("fit", help="derive a profile from local recording sessions")
    fit.add_argument("--output", required=True, help="new profile JSON path")
    fit.add_argument("--area-width", type=int, default=600)
    fit.add_argument("--area-height", type=int, default=300)
    fit.add_argument("sessions", nargs="+", help="training JSONL recordings")
    compare = commands.add_parser("compare", help="compare against separate held-out sessions")
    compare.add_argument("--train", nargs="+", required=True)
    compare.add_argument("--holdout", nargs="+", required=True)
    compare.add_argument("--duration", type=float, default=600,
                         help="virtual seconds generated for each algorithm (default: 600)")
    compare.add_argument("--seed", type=int, default=1234)
    compare.add_argument("--area-width", type=int, default=600)
    compare.add_argument("--area-height", type=int, default=300)
    compare.add_argument("--pause-mean-seconds", type=float, default=DEFAULT_PAUSE_MEAN)
    compare.add_argument("--pause-stddev-seconds", type=float, default=DEFAULT_PAUSE_STDDEV)
    args = parser.parse_args(argv)
    try:
        if args.command == "fit":
            logical_area(args.area_width, args.area_height)
            paths = unique_paths(args.sessions)
            if len({_digest(path) for path in paths}) != len(paths):
                raise ValueError("duplicate recording contents")
            profile = build_profile((read_session(path) for path in paths),
                                    args.area_width, args.area_height)
            write_profile(profile, args.output)
            print("Profile written to %s (%s)" % (args.output, profile["sample_counts"]))
        else:
            if not math.isfinite(args.duration) or not 1 <= args.duration <= 86400:
                raise ValueError("duration must be between 1 and 86400 seconds")
            if args.area_width < 40 or args.area_height < 40:
                raise ValueError("comparison requires area dimensions of at least 40")
            validate_pause_parameters(args.pause_mean_seconds, args.pause_stddev_seconds)
            _check_split(args.train, args.holdout)
            profile = build_profile((read_session(path) for path in args.train),
                                    args.area_width, args.area_height)
            heldout_summaries = [_summary([read_session(path)]) for path in args.holdout]
            real = _merge(heldout_summaries)
            if not sum(real[1].values()):
                raise ValueError("hold-out sessions contain no usable actions")
            results = {
                "note": "Raw input counts versus virtual HID reports; not receiving-host measurements.",
                "training_samples": profile["sample_counts"],
                "holdout_sessions": len(args.holdout), "virtual_seconds": args.duration,
                "seed": args.seed, "area_width": args.area_width, "area_height": args.area_height,
                "pause_mean_seconds": args.pause_mean_seconds,
                "pause_stddev_seconds": args.pause_stddev_seconds,
                "holdout_oversized_movements": sum(
                    1 for x, y in zip(real[0]["span_x"], real[0]["span_y"])
                    if x > profile["area"]["width"] or y > profile["area"]["height"]),
            }
            if len(heldout_summaries) > 1:
                results["real_session_variability"] = [
                    _comparison(_merge(heldout_summaries[:i] + heldout_summaries[i + 1:]), session)
                    for i, session in enumerate(heldout_summaries)
                ]
            else:
                results["real_session_variability"] = "At least two hold-out sessions are needed."
            for label in ("legacy", "personalized"):
                diagnostics = {}
                events = simulate(profile, label, args.duration, args.seed,
                                  args.area_width, args.area_height, diagnostics,
                                  args.pause_mean_seconds, args.pause_stddev_seconds)
                results[label] = _comparison(real, _summary([events]))
                results[label]["simulation_diagnostics"] = diagnostics
            print(json.dumps(results, indent=2, allow_nan=False))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print("Profile operation failed: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
