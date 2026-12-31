"""Argument handling, command dispatch, stdin and stdout."""

import json
import os
import sys
from pathlib import Path

from . import common, experiment, hooks, packaging, plan_usage, report, status

MODE_HELP = {
    "experiment": "experiment: new sessions are split between treated and control, and the report compares them.",
    "always": "always: every session gets the treatment. No new sessions join the experiment.",
    "off": "off: no directive, no compaction and no nudge. Run /token-diet:mode experiment to turn it back on.",
}


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    which, rest = (args[0], args[1:]) if args else ("report", [])
    commands = {
        "mode": lambda: cmd_mode(rest),
        "compact-at": lambda: cmd_compact_at(rest),
        "reduce-output": lambda: cmd_reduce_output(rest),
        "package": lambda: cmd_package(rest),
        "reset": cmd_reset,
        "hook": cmd_hook,
        "status": lambda: print(status.status_text()),
        "plan-json": cmd_plan_json,
    }
    commands.get(which, lambda: print(report.report_text()))()
    return 0


def cmd_hook():
    """Run one hook event from stdin. Always exits 0."""
    try:
        for out in hooks.handle(json.load(sys.stdin)):
            print(json.dumps(out))
    except Exception:  # nosec B110 # a measurement hook must never break the user's session
        pass


def cmd_reset():
    archive = experiment.reset()
    print(
        "Token Diet experiment reset. Sessions are measured from their next prompt on,"
        f" so earlier spend is left out. The old data is in the archive at {archive}."
    )


def cmd_plan_json():
    # The endpoint only: the add-on calls this after every turn and cannot wait for a probe.
    print(json.dumps(plan_usage.cached(common.state_dir() / "plan_usage.json", fetcher=plan_usage.fetch_api)))


def cmd_mode(args):
    if args:
        try:
            experiment.set_mode(args[0])
        except ValueError as exc:
            sys.exit(f"Token Diet: {exc}")
    print(f"Token Diet mode is {MODE_HELP[experiment.mode()]}")


def cmd_package(args):
    dest = Path(args[0] if args else "token-diet.plugin").resolve()
    threshold = experiment.compact_at()
    reduce = experiment.reduce_output()
    packaging.build_package(dest, threshold, reduce)
    print(
        f"Built {dest} with compaction at {common.fmt(threshold)} and reduce-output {'on' if reduce else 'off'}."
        " Install it in Cowork to replace the current plugin."
    )


def cmd_compact_at(args):
    if args:
        try:
            value = experiment.parse_tokens(args[0])
        except ValueError as exc:
            sys.exit(f"Token Diet: compaction threshold {exc}")
        experiment.save_compact_at(value)
    current = experiment.compact_at()
    print(f"Token Diet compacts treated sessions on resume once context reaches {common.fmt(current)}.")
    if os.environ.get("TOKEN_DIET_COMPACT_AT"):
        print("TOKEN_DIET_COMPACT_AT is set and overrides the saved value.")
    if args and common.in_cowork() and experiment.packaged_compact_at() != str(current):
        # Cowork wipes saved state between sessions, so the setting must travel inside the plugin file.
        cmd_package([str(packaging.cowork_outputs() / "token-diet.plugin")])
        print("Until you install it, the new value applies to this session only.")


def cmd_reduce_output(args):
    if args:
        try:
            experiment.save_reduce_output(args[0])
        except ValueError as exc:
            sys.exit(f"Token Diet: {exc}")
    on = experiment.reduce_output()
    if on:
        print("Token Diet reduce-output is on: treated sessions get the conciseness directive on every prompt.")
    else:
        print("Token Diet reduce-output is off: no session gets the conciseness directive. Compaction is unchanged.")
    if args and common.in_cowork() and experiment.packaged("reduce_output") is not on:
        # Cowork wipes saved state between sessions, so the setting must travel inside the plugin file.
        cmd_package([str(packaging.cowork_outputs() / "token-diet.plugin")])
        print("Until you install it, the new value applies to this session only.")
