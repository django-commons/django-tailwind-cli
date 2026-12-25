"""A management command that stands in for a third-party development server."""

import os
import signal
import sys
import time
from typing import Any

from django.core.management.base import BaseCommand

# What the process prints and runs after --exec. dj-spry replaces its process the same way.
_EXEC_SCRIPT = "import sys, time; print('fake_devserver ready: ' + ' '.join(sys.argv[1:]), flush=True); time.sleep(600)"


class Command(BaseCommand):
    help = "Print the arguments, then block until a signal ends the process."

    def add_arguments(self, parser: Any) -> None:  # noqa: ANN401
        parser.add_argument("args", nargs="*")
        parser.add_argument("--exec", action="store_true", help="Replace this process before serving.")
        parser.add_argument("--ignore-sigterm", action="store_true", help="Keep running on SIGTERM.")

    def handle(self, *args: str, **options: Any) -> None:  # noqa: ANN401
        if options["exec"]:
            os.execv(sys.executable, [sys.executable, "-c", _EXEC_SCRIPT, *args])
        if options["ignore_sigterm"]:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)

        self.stdout.write(f"fake_devserver ready (pid {os.getpid()}): {' '.join(args)}")
        self.stdout.flush()
        while True:
            time.sleep(60)
