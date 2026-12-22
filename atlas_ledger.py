"""
Persistent ATLAS submission ledger.

Prevents duplicate submissions across scheduler runs.

This module does not contact the ATLAS API.
"""

import fcntl
import json
import os
import tempfile
import math

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


LEDGER_FILE = Path("data/atlas_submission_ledger.json")
COOLDOWN_HOURS = 24

# Maximum frequency of submissions across all targets.
GLOBAL_COOLDOWN_HOURS = 24


@contextmanager
def locked_ledger(path):
    """
    Lock the ledger for a complete read-modify-write
    operation.

    The lock uses a separate file because the ledger
    itself is replaced atomically.
    """

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    lock_path = path.with_suffix(".lock")

    with open(lock_path, "a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)

        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def read_ledger(path=LEDGER_FILE):
    """
    Read and validate ATLAS submission records.

    Missing ledger means no previous submissions.
    Invalid records raise an exception.
    """

    path = Path(path)

    if not path.exists():
        return {}

    with open(path, "r") as file:
        records = json.load(file)

    if not isinstance(records, dict):
        raise ValueError("Invalid ATLAS ledger format.")

    for target, record in records.items():

        if not isinstance(target, str):
            raise ValueError("Invalid target name.")

        if not isinstance(record, dict):
            raise ValueError("Invalid submission record.")

        if record.get("status") not in (
            "pending",
            "submitted",
            "uncertain",
            "failed",
        ):
            raise ValueError("Invalid submission status.")

        timestamp = record.get("timestamp")

        if not isinstance(timestamp, str):
            raise ValueError("Missing submission timestamp.")

        submitted = datetime.fromisoformat(
            timestamp.replace("Z", "+00:00")
        )

        if submitted.tzinfo is None:
            raise ValueError(
                "Submission timestamp lacks timezone."
            )

        # Reject timestamps more than five minutes
        # in the future.
        now = datetime.now(timezone.utc)

        if (submitted - now).total_seconds() > 300:
            raise ValueError(
                "Submission timestamp is in the future."
            )

        # Validate the requested MJD interval.
        mjd_min = record.get("mjd_min")
        mjd_max = record.get("mjd_max")

        if (
            isinstance(mjd_min, bool)
            or isinstance(mjd_max, bool)
            or not isinstance(mjd_min, (int, float))
            or not isinstance(mjd_max, (int, float))
            or not math.isfinite(mjd_min)
            or not math.isfinite(mjd_max)
            or mjd_min >= mjd_max
        ):
            raise ValueError(
                "Invalid ATLAS MJD interval."
            )

        # Validate the ATLAS job identifier.
        job_id = record.get("job_id")

        if job_id is not None:
            if (
                isinstance(job_id, bool)
                or not isinstance(job_id, int)
                or job_id <= 0
            ):
                raise ValueError(
                    "Invalid ATLAS job identifier."
                )

    return records


def write_ledger(records, path=LEDGER_FILE):
    """
    Atomically replace the ledger.

    Caller must hold the ledger lock.
    """

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    temporary = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=path.parent,
            prefix=".atlas_ledger_",
            suffix=".tmp",
            delete=False,
        ) as file:

            temporary = file.name

            json.dump(records, file, indent=2)
            file.flush()
            os.fsync(file.fileno())

        os.replace(temporary, path)

    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def reserve_submission(
    target,
    mjd_min,
    mjd_max,
    path=LEDGER_FILE,
):
    """
    Reserve a submission before contacting ATLAS.

    Returns True if reservation succeeds.

    Pending, uncertain and failed attempts block
    automatic retries.

    Confirmed submissions enforce a 24-hour cooldown.
    """

    # Validate target name.
    if not isinstance(target, str) or not target.strip():
        raise ValueError("Invalid ATLAS target name.")

    # Validate requested MJD interval.
    if (
        isinstance(mjd_min, bool)
        or isinstance(mjd_max, bool)
        or not isinstance(mjd_min, (int, float))
        or not isinstance(mjd_max, (int, float))
        or not math.isfinite(mjd_min)
        or not math.isfinite(mjd_max)
        or mjd_min >= mjd_max
    ):
        raise ValueError("Invalid ATLAS MJD interval.")

    path = Path(path)
    now = datetime.now(timezone.utc)

    with locked_ledger(path):

        records = read_ledger(path)

        # Enforce a global submission limit across
        # every target in the ledger.
        #
        # This check occurs while holding the same
        # exclusive lock used for reservations.

        for other_target, record in records.items():

            status = record["status"]

            # Unresolved submissions block all new
            # requests until manually reconciled.
            if status in ("pending", "uncertain"):

                print(
                    "Global ATLAS submission blocked."
                )

                print(
                    f"Unresolved submission: {other_target}"
                )

                return False

            submitted = datetime.fromisoformat(
                record["timestamp"].replace(
                    "Z", "+00:00"
                )
            )

            age_hours = (
                now - submitted
            ).total_seconds() / 3600.0

            # Every recent submission attempt counts
            # toward the global 24-hour limit.
            if age_hours < GLOBAL_COOLDOWN_HOURS:

                print(
                    "Global ATLAS submission cooldown active."
                )

                print(
                    f"Most recent attempt: {other_target}"
                )

                print(
                    f"Attempt age: {age_hours:.2f} hours"
                )

                return False

        # Existing per-target safeguards remain active.
        previous = records.get(target)


        if previous:

            status = previous["status"]

            if status in ("pending", "uncertain", "failed"):
                return False

            submitted = datetime.fromisoformat(
                previous["timestamp"].replace(
                    "Z", "+00:00"
                )
            )

            age_hours = (
                now - submitted
            ).total_seconds() / 3600

            if age_hours < COOLDOWN_HOURS:
                return False

        records[target] = {
            "timestamp": now.isoformat(),
            "status": "pending",
            "job_id": None,
            "mjd_min": mjd_min,
            "mjd_max": mjd_max,
        }

        write_ledger(records, path)

        return True


def update_submission(
    target,
    status,
    job_id=None,
    path=LEDGER_FILE,
):
    """
    Update the outcome of a reserved submission.

    The original reservation timestamp is preserved.
    """

    if status not in (
        "submitted", "uncertain", "failed"
    ):
        raise ValueError("Invalid submission outcome.")

    path = Path(path)

    with locked_ledger(path):

        records = read_ledger(path)

        if target not in records:
            raise ValueError(
                f"No submission reservation for {target}"
            )

        if records[target]["status"] != "pending":
            raise ValueError(
                f"Submission for {target} is not pending."
            )

        records[target]["status"] = status
        records[target]["job_id"] = job_id

        write_ledger(records, path)
