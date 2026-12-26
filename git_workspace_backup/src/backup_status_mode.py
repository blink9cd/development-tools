"""``--mode status`` once its destination is known: every read, then the verdict.

Each read goes through one :class:`~backup_status_time.StatusTime`, so status ends by itself
before whoever runs it stops waiting. What the CLI knows of its process arrives as a
:class:`StatusRequest`, since the CLI's own Host is not importable from here.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TextIO

import backup_launchd
import backup_status
from backup_agent_args import pinned_destination_problems
from backup_checkout import Refused
from backup_config import BackupConfig
from backup_ledger import LedgerError, state_dir_for
from backup_machine import HostnameFn, MachineError, read_identity
from backup_status_time import (
    READ_AGENT,
    READ_CHECKOUT,
    READ_UPLOAD,
    StatusTime,
)


@dataclass(frozen=True)
class StatusRequest:
    """What status judges, and the process facts its reads need."""

    config: BackupConfig
    home: Path
    #: The tool's own directory under the home.
    state_base: Path
    uid: int
    waiter: backup_launchd.Waiter
    hostname: HostnameFn
    now: datetime
    #: Where a plist that cannot be read is warned about.
    err: TextIO


def judge_destination(
    request: StatusRequest, timed: StatusTime
) -> backup_status.Verdict:
    """The verdict on *request*'s destination, each read held to *timed*.

    Refuses a recorded state or identity that cannot be read.
    """
    config, base = request.config, request.state_base
    ctl = backup_launchd.host_launchctl(
        timed.runner(READ_AGENT), request.uid, request.waiter
    )
    agent = backup_launchd.installed_agent_reading(request.home, ctl)
    try:
        facts = backup_status.gather_facts(
            destination=config.destination,
            state=state_dir_for(base, config.destination),
            keep=config.keep,
            agent=agent.state,
            now=request.now,
            home=request.home,
            run=timed.runner(READ_UPLOAD),
            machine=read_identity(base, request.hostname),
            read_bounded=timed.read_manifest,
        )
    except (LedgerError, MachineError) as exc:
        # StateReadError included: a recorded state file that exists but cannot be read.
        raise Refused(str(exc)) from exc
    pinned = pinned_destination_problems(
        backup_launchd.plist_path(request.home), config.destination, request.err
    )
    return backup_status.judge(
        replace(
            facts,
            agent_problems=(*agent.problems, *pinned),
            checkout_timed_out=READ_CHECKOUT in timed.late,
            unchecked=timed.unchecked,
        )
    )
