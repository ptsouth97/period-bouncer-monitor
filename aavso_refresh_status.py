"""Persistent, fail-closed AAVSO refresh status for ATLAS scheduling.

This module performs no network requests. A caller must mark an attempt
pending before fetching AAVSO data and mark it successful only after the
entire retrieval and cache update have completed.
"""

import fcntl
import json
import math
import os
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

STATUS_FILE = Path("data/aavso_refresh_status.json")

ROUTINE_STATUS_FILE = Path(
    "data/aavso_routine_refresh_status.json"
)

FRESHNESS_HOURS = 24
_STATUSES = {"pending", "success", "failed"}


def _utc_now():
    return datetime.now(timezone.utc)


def _parse_time(value):
    if not isinstance(value, str):
        raise ValueError("Missing or invalid UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Invalid timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must have a timezone")
    return parsed.astimezone(timezone.utc)


def _validate_target(target):
    if not isinstance(target, str) or not target.strip() or target != target.strip():
        raise ValueError("Invalid AAVSO target name")


def _validate_lookback(days):
    if isinstance(days, bool) or not isinstance(days, (int, float)):
        raise ValueError("Invalid lookback days")
    if not math.isfinite(days) or days <= 0:
        raise ValueError("Lookback days must be positive and finite")


def read_status(path=STATUS_FILE):
    """Read and validate the full status file. Corruption raises an error."""
    path = Path(path)
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as stream:
        records = json.load(stream)
    if not isinstance(records, dict):
        raise ValueError("Invalid AAVSO status file")
    for target, record in records.items():
        _validate_target(target)
        if not isinstance(record, dict) or record.get("status") not in _STATUSES:
            raise ValueError(f"Invalid status record for {target}")
        attempt_id = record.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError(f"Missing attempt ID for {target}")
        _validate_lookback(record.get("lookback_days"))
        started = _parse_time(record.get("started_at"))
        if (started - _utc_now()).total_seconds() > 300:
            raise ValueError(f"Future attempt timestamp for {target}")
        completed = record.get("completed_at")
        if record["status"] == "pending":
            if completed is not None:
                raise ValueError(f"Pending attempt has completion time for {target}")
        else:
            finished = _parse_time(completed)
            if (finished - _utc_now()).total_seconds() > 300:
                raise ValueError(f"Future completion timestamp for {target}")
            if finished < started:
                raise ValueError(f"Completion precedes start for {target}")

        # Validate optional routine synchronization
        # history without changing the historical
        # ATLAS verification schema.
        if path == ROUTINE_STATUS_FILE:
            has_timestamp = "last_success_at" in record
            has_lookback = (
                "last_success_lookback_days" in record
            )

            if has_timestamp != has_lookback:
                raise ValueError(
                    f"Incomplete routine history for {target}"
                )

            if has_timestamp:
                success_at = record["last_success_at"]
                success_lookback = record[
                    "last_success_lookback_days"
                ]

                if (success_at is None) != (
                    success_lookback is None
                ):
                    raise ValueError(
                        f"Inconsistent routine history for {target}"
                    )

                if success_at is not None:
                    success_time = _parse_time(success_at)

                    if (
                        success_time - _utc_now()
                    ).total_seconds() > 300:
                        raise ValueError(
                            f"Future routine success for {target}"
                        )

                    _validate_lookback(success_lookback)

                    if (
                        record["status"] == "pending"
                        and success_time > started
                    ):
                        raise ValueError(
                            f"Routine success follows pending "
                            f"attempt for {target}"
                        )

                    if (
                        record["status"] != "pending"
                        and success_time > finished
                    ):
                        raise ValueError(
                            f"Routine success follows completion "
                            f"for {target}"
                        )

        if path == ROUTINE_STATUS_FILE:

            has_coverage = (
                "coverage_incomplete" in record
            )

            has_reason = (
                "coverage_gap_reason" in record
            )

            if has_coverage != has_reason:
                raise ValueError(
                    f"Incomplete coverage metadata for {target}"
                )

            if has_coverage:

                incomplete = record[
                    "coverage_incomplete"
                ]

                reason = record[
                    "coverage_gap_reason"
                ]

                if not isinstance(incomplete, bool):
                    raise ValueError(
                        f"Invalid coverage flag for {target}"
                    )

                if incomplete:

                    if (
                        not isinstance(reason, str)
                        or not reason.strip()
                    ):
                        raise ValueError(
                            f"Missing coverage-gap reason "
                            f"for {target}"
                        )

                elif reason is not None:
                    raise ValueError(
                        f"Unexpected coverage-gap reason "
                        f"for {target}"
                    )

        if (
            path == ROUTINE_STATUS_FILE
            and "historical_coverage_unknown" in record
        ):

            if not isinstance(
                record["historical_coverage_unknown"],
                bool,
            ):
                raise ValueError(
                    f"Invalid historical coverage "
                    f"uncertainty for {target}"
                )

    return records


@contextmanager
def _locked(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _atomic_write(records, path):
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=".aavso_refresh_", suffix=".tmp", delete=False,
        ) as stream:
            temporary = stream.name
            json.dump(records, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def begin_refresh(target, lookback_days, path=STATUS_FILE):
    """Mark a refresh pending BEFORE the API call; return its unique attempt ID.

    A newer attempt supersedes an older one. An older worker cannot mark
    the newer attempt successful or failed.
    """
    _validate_target(target)
    _validate_lookback(lookback_days)
    path = Path(path)
    attempt_id = uuid.uuid4().hex
    with _locked(path):
        records = read_status(path)
        previous = records.get(target, {})

        records[target] = {
            "attempt_id": attempt_id,
            "status": "pending",
            "started_at": _utc_now().isoformat(),
            "completed_at": None,
            "lookback_days": lookback_days,
        }

        if path == ROUTINE_STATUS_FILE:
            last_success_at = previous.get(
                "last_success_at"
            )

            last_success_lookback = previous.get(
                "last_success_lookback_days"
            )

            if (
                last_success_at is None
                and previous.get("status") == "success"
            ):
                last_success_at = previous.get(
                    "completed_at"
                )
                last_success_lookback = previous.get(
                    "lookback_days"
                )

            records[target]["last_success_at"] = (
                last_success_at
            )

            records[target]["last_success_lookback_days"] = (
                last_success_lookback
            )

            # Preserve unresolved coverage gaps.
            # Successful routine synchronization
            # must not silently clear an older gap.
            records[target]["coverage_incomplete"] = (
                previous.get("coverage_incomplete", False)
            )

            records[target]["coverage_gap_reason"] = (
                previous.get("coverage_gap_reason")
            )

            # Routine synchronization does not
            # establish historical completeness.
            #
            # Preserve existing uncertainty.
            # Legacy records without this field
            # remain conservatively unknown.
            records[target]["historical_coverage_unknown"] = (
                previous.get(
                    "historical_coverage_unknown",
                    True,
                )
            )

        _atomic_write(records, path)
    return attempt_id


def finish_refresh(target, attempt_id, success, path=STATUS_FILE):
    """Finish an attempt only if its ID is still current.

    Call with success=True ONLY after all AAVSO pages were retrieved and
    the cache was successfully updated (even if no new observations exist).
    """
    _validate_target(target)
    if not isinstance(success, bool):
        raise ValueError("success must be a boolean")
    path = Path(path)
    with _locked(path):
        records = read_status(path)
        record = records.get(target)
        if not record or record["attempt_id"] != attempt_id:
            raise ValueError("Unknown or superseded refresh attempt")
        if record["status"] != "pending":
            raise ValueError("Refresh attempt already completed")
        record["status"] = "success" if success else "failed"
        record["completed_at"] = _utc_now().isoformat()

        if path == ROUTINE_STATUS_FILE and success:
            record["last_success_at"] = (
                record["completed_at"]
            )

            record["last_success_lookback_days"] = (
                record["lookback_days"]
            )

        _atomic_write(records, path)



def calculate_routine_recovery_lookback(
    target,
    now=None,
    status_path=None,
):
    """
    Calculate bounded routine AAVSO recovery coverage.

    Returns:
        lookback_days
        coverage_incomplete
        reason

    Does not perform network requests or modify
    synchronization status.
    """

    _validate_target(target)

    if now is None:
        now = _utc_now()

    if not isinstance(now, datetime):
        raise ValueError("Invalid recovery reference time")

    if now.tzinfo is None:
        raise ValueError(
            "Recovery reference time must be timezone-aware"
        )

    now = now.astimezone(timezone.utc)

    if status_path is None:
        status_path = ROUTINE_STATUS_FILE

    records = read_status(status_path)

    record = records.get(target)

    if record is None:
        return {
            "lookback_days": 30,
            "coverage_incomplete": True,
            "reason": "No routine synchronization history",
            "source_attempt_id": None,
        }

    source_attempt_id = record["attempt_id"]

    last_success = record.get("last_success_at")

    if (
        last_success is None
        and record["status"] == "success"
    ):
        # Compatibility with older successful
        # routine synchronization records.
        last_success = record["completed_at"]

    if last_success is None:
        return {
            "lookback_days": 30,
            "coverage_incomplete": True,
            "reason": "No previous successful synchronization",
            "source_attempt_id": source_attempt_id,
        }

    last_success_time = _parse_time(last_success)

    elapsed_days = (
        now - last_success_time
    ).total_seconds() / 86400.0

    if elapsed_days < 0:
        raise ValueError(
            "Last synchronization is in the future"
        )

    # Normal synchronization uses a two-day
    # lookback. Expand coverage only when more
    # than one day has elapsed since success.
    if elapsed_days <= 1.0:
        required_days = 2
    else:
        required_days = (
            math.ceil(elapsed_days) + 2
        )

    coverage_incomplete = required_days > 30

    lookback_days = min(
        30,
        required_days,
    )

    return {
        "lookback_days": lookback_days,
        "coverage_incomplete": coverage_incomplete,
        "reason": (
            "Recovery exceeds 30-day limit"
            if coverage_incomplete
            else "Routine synchronization recovery"
        ),
        "source_attempt_id": source_attempt_id,
    }



def record_routine_coverage_gap(
    target,
    recovery_decision,
    status_path=None,
):
    """
    Persist an unresolved routine AAVSO coverage gap.

    Updates only coverage metadata while holding
    the status-file lock.

    Does not modify synchronization attempts,
    timestamps, or historical ATLAS verification.
    """

    _validate_target(target)

    if status_path is None:
        status_path = ROUTINE_STATUS_FILE

    status_path = Path(status_path)

    if not isinstance(recovery_decision, dict):
        raise ValueError("Invalid recovery decision")

    lookback = recovery_decision.get(
        "lookback_days"
    )

    incomplete = recovery_decision.get(
        "coverage_incomplete"
    )

    reason = recovery_decision.get(
        "reason"
    )

    source_attempt_id = recovery_decision.get(
        "source_attempt_id"
    )

    if (
        not isinstance(source_attempt_id, str)
        or not source_attempt_id
    ):
        raise ValueError(
            "Missing or invalid recovery source attempt ID"
        )

    _validate_lookback(lookback)

    if lookback > 30:
        raise ValueError(
            "Recovery lookback exceeds 30 days"
        )

    if not isinstance(incomplete, bool):
        raise ValueError(
            "Invalid recovery coverage flag"
        )

    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(
            "Invalid recovery decision reason"
        )

    with _locked(status_path):

        records = read_status(status_path)

        record = records.get(target)

        if record is None:
            raise ValueError(
                f"{target}: No routine synchronization "
                "record exists."
            )

        # Reject decisions calculated from a
        # superseded synchronization attempt.
        # This comparison occurs under the lock.
        if record["attempt_id"] != source_attempt_id:
            return False

        # Never clear an existing unresolved gap.
        if record.get("coverage_incomplete", False):
            return False

        # Independently calculate the required
        # recovery interval from the current
        # synchronization history.
        #
        # The status-file lock remains held.
        current_decision = (
            calculate_routine_recovery_lookback(
                target,
                status_path=status_path,
            )
        )

        if (
            current_decision["source_attempt_id"]
            != source_attempt_id
        ):
            return False

        if (
            current_decision["lookback_days"]
            != lookback
            or current_decision["coverage_incomplete"]
            != incomplete
            or current_decision["reason"]
            != reason
        ):
            return False

        # Complete recovery requires no warning.
        if not incomplete:
            return False

        record["coverage_incomplete"] = True
        record["coverage_gap_reason"] = reason

        _atomic_write(
            records,
            status_path,
        )

        return True


def is_refresh_fresh(
    target, path=STATUS_FILE, max_age_hours=FRESHNESS_HOURS,
    minimum_lookback_days=0,
):
    """Fail closed for missing, failed, pending, stale, or invalid records.

    minimum_lookback_days allows callers to require a sufficiently broad
    AAVSO query; zero means no additional lookback requirement.
    """
    _validate_target(target)
    if (isinstance(max_age_hours, bool) or not isinstance(max_age_hours, (int, float))
            or not math.isfinite(max_age_hours) or max_age_hours <= 0):
        raise ValueError("Invalid maximum refresh age")
    if (isinstance(minimum_lookback_days, bool)
            or not isinstance(minimum_lookback_days, (int, float))
            or not math.isfinite(minimum_lookback_days)
            or minimum_lookback_days < 0):
        raise ValueError("Invalid minimum lookback")
    try:
        record = read_status(path).get(target)
        if not record or record["status"] != "success":
            return False
        if record["lookback_days"] < minimum_lookback_days:
            return False
        age_hours = (_utc_now() - _parse_time(record["completed_at"])).total_seconds() / 3600
        return 0 <= age_hours <= max_age_hours
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


def is_atlas_coverage_fresh(
    target,
    max_age_hours=FRESHNESS_HOURS,
    minimum_lookback_days=30,
    verification_path=STATUS_FILE,
    routine_path=ROUTINE_STATUS_FILE,
):
    """
    Verify AAVSO coverage for ATLAS scheduling.

    Requires successful historical verification.

    A newer failed or pending routine refresh
    invalidates the earlier verification.

    Missing routine records are permitted for
    backward compatibility.
    """

    if not is_refresh_fresh(
        target,
        path=verification_path,
        max_age_hours=max_age_hours,
        minimum_lookback_days=minimum_lookback_days,
    ):
        return False

    try:
        verification = read_status(
            verification_path
        )[target]

        routine = read_status(
            routine_path
        ).get(target)

        if routine is None:
            return True

        if routine["status"] == "success":
            return True

        verification_time = _parse_time(
            verification["completed_at"]
        )

        routine_time = _parse_time(
            routine["started_at"]
        )

        return routine_time <= verification_time

    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        json.JSONDecodeError,
    ):
        return False
