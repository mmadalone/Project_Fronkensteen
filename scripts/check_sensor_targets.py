#!/usr/bin/env python3
"""Fail when an action switches a SENSOR with input_boolean / input_text / ...

Runtime helpers became state.set() sensors in March 2026. `input_boolean.turn_on`
on a sensor does nothing: Home Assistant finds no such entity in that domain and
only logs "Referenced entities ... are missing". Eight places still did it nine
months later; therapy and interview sessions ended the moment they began.

Use pyscript.set_sensor_value (YAML) or state.set() (pyscript). See AP-99.

Checked: blueprints (literal targets, `!input` defaults, and {{ variables }} that
come from an input), packages, and pyscript service calls.

Not a finding: a step under `if` whose condition tests the entity's type
(startswith('sensor.')), such as the theatrical_mode fallback.

Usage: check_sensor_targets.py [repo_root]
"""
import ast
import pathlib
import re
import sys

import yaml

DOMAINS = ("input_boolean", "input_text", "input_number", "input_select", "input_datetime", "input_button")


class Loader(yaml.SafeLoader):
    """SafeLoader that keeps `!input name` and ignores other HA tags."""


class Input(str):
    pass


Loader.add_multi_constructor("!", lambda l, suffix, node: Input(node.value) if suffix == "input" else None)


def walk(node, guarded=False):
    """Yield (action step, is it under an if that tests the entity type)."""
    if isinstance(node, dict):
        if "action" in node or "service" in node:
            yield node, guarded
        inner = guarded or ("if" in node and "startswith('sensor.')" in str(node["if"]))
        for key, value in node.items():
            yield from walk(value, inner)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value, guarded)


def input_defaults(section):
    for name, spec in (section or {}).items():
        if isinstance(spec, dict) and "input" in spec:
            yield from input_defaults(spec["input"])
        else:
            yield name, (spec or {}).get("default")


def input_variables(node, found):
    """Collect variables that are a plain `!input`: name -> input name."""
    if isinstance(node, dict):
        variables = node.get("variables")
        if isinstance(variables, dict):
            for name, value in variables.items():
                if isinstance(value, Input):
                    found[name] = str(value)
        for value in node.values():
            input_variables(value, found)
    elif isinstance(node, list):
        for value in node:
            input_variables(value, found)
    return found


def sensors(value):
    values = value if isinstance(value, list) else [value]
    return [v for v in values if isinstance(v, str) and v.startswith("sensor.")]


def check_yaml(path):
    doc = yaml.load(path.read_text(encoding="utf-8"), Loader)
    if not isinstance(doc, dict):
        return
    defaults = dict(input_defaults((doc.get("blueprint") or {}).get("input")))
    body = {k: v for k, v in doc.items() if k != "blueprint"}
    variables = input_variables(body, {})
    for step, guarded in walk(body):
        action = str(step.get("action") or step.get("service") or "")
        if action.split(".")[0] not in DOMAINS or guarded:
            continue
        for part in (step.get("target"), step.get("data")):
            targets = part.get("entity_id") if isinstance(part, dict) else None
            for target in targets if isinstance(targets, list) else [targets]:
                if isinstance(target, Input):
                    hit = sensors(defaults.get(str(target)))
                    name = f"!input {target}"
                elif isinstance(target, str):
                    match = re.fullmatch(r"\{\{\s*(\w+)\s*(\|[^}]*)?\}\}", target.strip())
                    source = variables.get(match.group(1)) if match else None
                    hit = sensors(defaults.get(source)) if source else sensors(target)
                    name = target
                else:
                    continue
                if hit:
                    yield f"{path}: {step.get('alias') or action}: {action} on {name} ({hit[0]})"


def check_python(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    constants = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Constant):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value.value

    def value_of(node):
        if isinstance(node, ast.Constant):
            return node.value
        return constants.get(node.id) if isinstance(node, ast.Name) else None

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and len(node.args) >= 2 and value_of(node.args[0]) in DOMAINS):
            continue
        targets = [k.value for k in node.keywords if k.arg == "entity_id"]
        for arg in node.args[2:]:
            if isinstance(arg, ast.Dict):
                targets += [v for k, v in zip(arg.keys, arg.values) if k is not None and value_of(k) == "entity_id"]
        for target in targets:
            for item in target.elts if isinstance(target, (ast.List, ast.Tuple)) else [target]:
                if sensors(value_of(item)):
                    yield f"{path}:{node.lineno}: {value_of(node.args[0])}.{value_of(node.args[1])} on {value_of(item)}"


def main():
    root = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    problems, files = [], 0
    for pattern, check in (("automation/*.yaml", check_yaml), ("script/*.yaml", check_yaml), ("packages/*.yaml", check_yaml),
                           ("pyscript/*.py", check_python), ("pyscript/modules/*.py", check_python)):
        for path in sorted(root.glob(pattern)):
            files += 1
            problems += list(check(path))
    if not files:
        sys.exit(f"No files found under {root.resolve()}: wrong directory?")
    for problem in problems:
        print(problem)
    if problems:
        sys.exit(f"\n{len(problems)} action(s) switch a sensor with an input_* action, which does nothing. "
                 "Use pyscript.set_sensor_value or state.set() (AP-99).")
    print(f"No input_* action targets a sensor ({files} files).")


if __name__ == "__main__":
    main()
