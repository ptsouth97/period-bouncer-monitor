"""
Persistent AAVSO initial-recovery obligations.

Recovery obligations are independent of routine
synchronization attempts and historical ATLAS
verification.

This module performs no network requests.
"""

import json
import math

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import fcntl
import os
import tempfile

from contextlib import contextmanager

OBLIGATIONS_FILE = Path(
    "data/aavso_initial_recovery_obligations.json"
)


def validate_obligation(target, record):
    """
    Validate one initial-recovery obligation.

    Does not modify the record or filesystem.
    """

    if (
        not isinstance(target, str)
        or not target.strip()
        or target != target.strip()
    ):
        raise ValueError("Invalid target name")

    if not isinstance(record, dict):
        raise ValueError("Invalid recovery obligation")

    required_fields = {
        "recovery_pending",
        "required_lookback_days",
        "recovery_start_date",
        "recovery_end_date",
        "created_at",
        "completed_at",
    }

    if set(record) != required_fields:
        raise ValueError(
            f"Incomplete or unexpected recovery fields "
            f"for {target}"
        )

    pending = record["recovery_pending"]

    if not isinstance(pending, bool):
        raise ValueError("Invalid recovery pending flag")

    days = record["required_lookback_days"]

    if (
        isinstance(days, bool)
        or not isinstance(days, (int, float))
        or not math.isfinite(days)
        or days <= 0
        or days > 30
    ):
        raise ValueError("Invalid recovery lookback")

    start_value = record["recovery_start_date"]
    end_value = record["recovery_end_date"]

    if (
        not isinstance(start_value, str)
        or not isinstance(end_value, str)
    ):
        raise ValueError("Invalid recovery dates")

    try:
        start_date = date.fromisoformat(start_value)
        end_date = date.fromisoformat(end_value)

    except ValueError as exc:
        raise ValueError(
            "Invalid recovery date format"
        ) from exc

    if start_date > end_date:
        raise ValueError("Reversed recovery dates")

    if (end_date - start_date).days != days:
        raise ValueError(
            "Recovery interval does not match lookback"
        )

    def parse_timestamp(value):
        if not isinstance(value, str):
            raise ValueError("Invalid recovery timestamp")

        try:
            parsed = datetime.fromisoformat(
                value.replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError(
                "Invalid recovery timestamp"
            ) from exc

        if parsed.tzinfo is None:
            raise ValueError(
                "Recovery timestamp must be timezone-aware"
            )

        return parsed.astimezone(timezone.utc)

    created = parse_timestamp(record["created_at"])

    if (
        created - datetime.now(timezone.utc)
    ).total_seconds() > 300:
        raise ValueError(
            "Recovery creation timestamp is in the future"
        )

    completed_value = record["completed_at"]

    if pending:
        if completed_value is not None:
            raise ValueError(
                "Pending recovery cannot be completed"
            )

    else:
        if completed_value is None:
            raise ValueError(
                "Completed recovery requires timestamp"
            )

        completed = parse_timestamp(completed_value)

        if completed < created:
            raise ValueError(
                "Recovery completed before creation"
            )

        if (
            completed - datetime.now(timezone.utc)
        ).total_seconds() > 300:
            raise ValueError(
                "Recovery completion timestamp is in the future"
            )


def read_obligations(path=OBLIGATIONS_FILE):
    """
    Read and validate recovery obligations.

    A missing file represents no recorded
    obligations.

    Malformed files fail closed.
    """

    path = Path(path)

    if not path.exists():
        return {}

    with path.open("r", encoding="utf-8") as stream:
        records = json.load(stream)

    if not isinstance(records, dict):
        raise ValueError(
            "Invalid recovery obligations file"
        )

    for target, record in records.items():
        validate_obligation(target, record)

    return records


@contextmanager
def _locked(path):
    """
    Acquire an exclusive lock for recovery obligations.

    All cooperating writers must use this lock.
    """

    path = Path(path)

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    lock_path = path.with_name(
        path.name + ".lock"
    )

    with lock_path.open("a") as lock:

        fcntl.flock(
            lock.fileno(),
            fcntl.LOCK_EX,
        )

        try:
            yield

        finally:
            fcntl.flock(
                lock.fileno(),
                fcntl.LOCK_UN,
            )


def _atomic_write(records, path):
    """
    Validate and atomically replace recovery obligations.

    Caller must hold the corresponding file lock.
    """

    path = Path(path)

    if not isinstance(records, dict):
        raise ValueError(
            "Invalid recovery obligations collection"
        )

    for target, record in records.items():
        validate_obligation(target, record)

    temporary = None

    try:

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".aavso_recovery_",
            suffix=".tmp",
            delete=False,
        ) as stream:

            temporary = stream.name

            json.dump(
                records,
                stream,
                indent=2,
                sort_keys=True,
            )

            stream.write("\n")
            stream.flush()

            os.fsync(
                stream.fileno()
            )

        os.replace(
            temporary,
            path,
        )

    finally:

        if (
            temporary is not None
            and os.path.exists(temporary)
        ):

            os.unlink(temporary)


def create_obligation(
    target,
    required_lookback_days=30,
    path=OBLIGATIONS_FILE,
):
    """
    Create an initial AAVSO recovery obligation.

    Does not perform synchronization or network
    requests.

    Existing obligations cannot be overwritten.
    """

    if (
        not isinstance(target, str)
        or not target.strip()
        or target != target.strip()
    ):
        raise ValueError("Invalid target name")

    if (
        isinstance(required_lookback_days, bool)
        or not isinstance(required_lookback_days, int)
        or not 1 <= required_lookback_days <= 30
    ):
        raise ValueError("Invalid recovery lookback")

    path = Path(path)

    with _locked(path):

        records = read_obligations(path)

        if target in records:
            raise ValueError(
                f"{target}: Recovery obligation "
                "already exists."
            )

        now = datetime.now(timezone.utc)

        end_date = now.date()

        start_date = end_date - timedelta(
            days=required_lookback_days
        )

        record = {
            "recovery_pending": True,
            "required_lookback_days":
                required_lookback_days,
            "recovery_start_date":
                start_date.isoformat(),
            "recovery_end_date":
                end_date.isoformat(),
            "created_at": now.isoformat(),
            "completed_at": None,
        }

        validate_obligation(target, record)

        records[target] = record

        _atomic_write(
            records,
            path,
        )

        return record.copy()
