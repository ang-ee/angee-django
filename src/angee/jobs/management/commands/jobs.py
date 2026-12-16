"""Read fresh job evidence in the current runtime environment."""

import json
import math
from pathlib import Path
from threading import TIMEOUT_MAX
from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from angee.jobs.status import snapshot


class Command(BaseCommand):
    help = "Inspect jobs and check worker coverage."
    requires_system_checks: list[str] = []

    def add_arguments(self, parser: CommandParser) -> None:
        commands = parser.add_subparsers(dest="subcommand", required=True)
        status = commands.add_parser("status", help="Take a fresh worker and broker snapshot.")
        status.add_argument("--check", choices=["coverage"])
        layout = status.add_mutually_exclusive_group()
        layout.add_argument("--layout", help="Override ANGEE_JOB_LAYOUT for this check.")
        layout.add_argument("--layout-from", metavar="PATH", help="Check against the current rendered angee.yaml.")
        status.add_argument("--timeout", type=float, default=10, help="Total seconds (default 10).")
        status.add_argument("--json", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        timeout = options["timeout"]
        if not math.isfinite(timeout) or not 0 < timeout <= TIMEOUT_MAX:
            self.stderr.write("Invalid timeout")
            raise SystemExit(2)
        path = options["layout_from"]
        result = snapshot(layout=Path(path) if path is not None else options["layout"], timeout=timeout)
        if options["json"]:
            self.stdout.write(json.dumps(result))
        else:
            self.stdout.write(f"Coverage {('certified', 'failed', 'unknown')[result['coverage']]}")
            self.stdout.write(f"Layout {result['layout'] or 'unknown'} ({result['fingerprint'] or '-'})")
            self.stdout.write(f"Routing {result['routing']}")
            for worker in result["workers"]:
                label = worker["node"] or worker["role"] or "?"
                self.stdout.write(f"Worker {label} {worker['classification']}")
                if "queues" in worker:
                    self.stdout.write(
                        f"  {worker['role']} pid={worker['pid']} {worker['pool']} x {worker['concurrency']} "
                        f"queues={','.join(worker['queues'])} layout={worker['layout']} routing={worker['routing']}"
                    )
                    for queue, counts in worker["per_queue"].items():
                        self.stdout.write(f"  {queue} {counts}")
                    for task in worker["active"]:
                        self.stdout.write(f"  {task['name']} on {task['queue']} started={task['started']}")
            for queue, data in result["queues"].items():
                self.stdout.write(
                    f"Queue {queue} ready={data['ready']} consumers={','.join(data['consumers']) or '-'} "
                    f"kinds={','.join(data['kinds']) or '-'} routed_by={','.join(data['routed_by']) or '-'}"
                )
            self.stdout.write(result["note"])
            self.stdout.write(
                f"Broker {result['broker']} unacked={result['unacked']} by queue={result['unacked_by_queue']}"
            )
            for finding in result["findings"]:
                self.stdout.write(finding)
        if options["check"] and result["coverage"]:
            raise SystemExit(result["coverage"])
        if not result["observed"] or result["broker"] == "deadline":
            raise SystemExit(2)
