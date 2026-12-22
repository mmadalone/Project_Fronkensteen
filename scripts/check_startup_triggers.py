#!/usr/bin/env python3
"""Fail on an event trigger for `homeassistant_started`.

Before Home Assistant 2026.8, automation triggers are armed inside the handler of
EVENT_HOMEASSISTANT_STARTED, so a `trigger: event` / `event_type:
homeassistant_started` misses the very event that arms it and never fires at
boot. The integration supports HA 2025.7 and later, and the blueprints claim
2024.10. `trigger: homeassistant` / `event: start` fires once Home Assistant has
started on every version (special-cased before 2026.8, `listen_once` of the
started event from 2026.8 on). See AP-105.

This was flipped three times (2026-05-08, 2026-08-14, 2026-08-20) by a project
rule that said the opposite; this check keeps it from happening again.

Checked: blueprints (automation/, script/) and packages. Any trigger or
wait_for_trigger entry counts.

Usage: check_startup_triggers.py [repo_root]
"""
import pathlib
import sys

import yaml


class Loader(yaml.SafeLoader):
    """SafeLoader that ignores Home Assistant tags (!input, !secret, ...)."""


Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def walk(node, where=""):
    """Yield (location, mapping) for every mapping in the document."""
    if isinstance(node, dict):
        yield where, node
        for key, value in node.items():
            yield from walk(value, f"{where}/{key}" if where else str(key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, f"{where}[{index}]")


def started_event(node):
    platform = node.get("trigger", node.get("platform"))
    types = node.get("event_type")
    types = types if isinstance(types, list) else [types]
    return platform == "event" and "homeassistant_started" in types


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    problems, files = [], 0
    for pattern in ("automation/*.yaml", "script/*.yaml", "packages/*.yaml"):
        for path in sorted(root.glob(pattern)):
            files += 1
            doc = yaml.load(path.read_text(encoding="utf-8"), Loader)
            for where, node in walk(doc):
                if started_event(node):
                    label = node.get("alias") or node.get("id") or where
                    problems.append(f"{path}: {label}: trigger: event / event_type: homeassistant_started")
    if not files:
        sys.exit(f"No files found under {root.resolve()}: wrong directory?")
    for problem in problems:
        print(problem)
    if problems:
        sys.exit(f"\n{len(problems)} event trigger(s) on homeassistant_started. They never fire at boot before "
                 "Home Assistant 2026.8. Use `trigger: homeassistant` / `event: start` and keep the id (AP-105).")
    print(f"No event trigger on homeassistant_started ({files} files).")


if __name__ == "__main__":
    main()
