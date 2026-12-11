"""Inspect, or retire read-only, every Pi session created before a host cutover.

Default is observation only (no row is written). --apply needs the exact
candidate count from a prior observation (--confirm-count) and a request id;
a changed candidate set is refused, never widened. See pi_retirement for what
retirement does and does not do.
"""
import json

from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_datetime

from ai_assistant import pi_retirement
from ai_assistant.policy import AiError


class Command(BaseCommand):
    help = "Inspect or read-only retire Pi sessions whose execution host was replaced."

    def add_arguments(self, parser):
        parser.add_argument("--created-before", required=True, help="ISO-8601 time with offset, e.g. 2026-12-12T00:00:00+08:00")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--request-id")
        parser.add_argument("--confirm-count", type=int)
        parser.add_argument("--host", default="windows-wsl")

    def handle(self, *args, **options):
        cutoff = parse_datetime(options["created_before"] or "")
        if cutoff is None or cutoff.tzinfo is None:
            raise CommandError("--created-before must be an ISO-8601 time with an explicit offset")
        try:
            if not options["apply"]:
                result = pi_retirement.observation(cutoff)
            else:
                if not options["request_id"] or options["confirm_count"] is None:
                    raise CommandError("--apply requires --request-id and --confirm-count from a prior observation")
                result = pi_retirement.retire(cutoff, request_id=options["request_id"],
                                              confirm_count=options["confirm_count"], host=options["host"])
        except AiError as error:
            raise CommandError(f"{error.code}: {error}") from error
        self.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True))
