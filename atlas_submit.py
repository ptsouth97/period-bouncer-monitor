from datetime import datetime, timezone
from atlas_test import (
    download_atlas_job,
    get_latest_cached_photometry,
)
from astropy.coordinates import SkyCoord
import astropy.units as u

from atlas_test import get_target_coordinates

import requests
import config
import pandas as pd

from pathlib import Path
from priority import evaluate_target
from atlas_ledger import (
    reserve_submission,
    update_submission,
)
from aavso_refresh_status import is_refresh_fresh
import math
from astropy.time import Time
from atlas_visibility import atlas_seasonally_eligible


# Target configuration
TARGET_NAME = "LL And"
RA = 10.464554
DEC = 26.622512

LOOKBACK_DAYS = 100

# Targets retained in the monitor but excluded from
# automated ATLAS outburst-surveillance scheduling.
OUTBURST_MONITORING_EXCLUSIONS = {
    "OR And",
}

# Allow existing jobs to be reused within this tolerance.
REFRESH_TOLERANCE_DAYS = 1.0

# Minimum interval between ATLAS requests for a target.
REFRESH_INTERVAL_HOURS = 24

# Safety setting
DRY_RUN = True

BASE_URL = config.ATLAS_API_URL.rstrip("/")

HEADERS = {
    "Authorization": f"Token {config.ATLAS_API_TOKEN}"
}


def current_mjd():
    """Return the current Modified Julian Date."""
    return (
        datetime.now(timezone.utc).timestamp() / 86400.0
        + 40587.0
    )


def get_existing_jobs():
    """Retrieve all ATLAS jobs, including paginated results."""

    jobs = []

    url = f"{BASE_URL}/queue/"
    params = {
        "format": "json",
        "pagesize": 100,
    }

    while url:
        response = requests.get(
            url,
            headers=HEADERS,
            params=params,
            timeout=30,
        )

        response.raise_for_status()

        data = response.json()
        jobs.extend(data.get("results", []))

        url = data.get("next")
        params = None

    return jobs


def find_matching_job(jobs, mjd_min, mjd_max):
    """Find an existing job covering the requested interval."""

    for job in jobs:

        job_ra = job.get("ra")
        job_dec = job.get("dec")
        job_min = job.get("mjd_min")
        job_max = job.get("mjd_max")

        if None in (job_ra, job_dec, job_min):
            continue

        coordinates_match = (
            abs(float(job_ra) - RA) < 0.00001
            and abs(float(job_dec) - DEC) < 0.00001
        )

        dates_match = (
            float(job_min) <= mjd_min
            and (
                job_max is None
                or float(job_max) >= mjd_max - REFRESH_TOLERANCE_DAYS
            )
        )

        if coordinates_match and dates_match:
            return job

    return None


def job_age_hours(job):
    """
    Return hours elapsed since an ATLAS job was submitted.

    Returns None if the timestamp is unavailable or invalid.
    """

    timestamp = job.get("timestamp")

    if not timestamp:
        return None

    try:
        submitted = datetime.fromisoformat(
            timestamp.replace("Z", "+00:00")
        )

        now = datetime.now(timezone.utc)

        age = (now - submitted).total_seconds() / 3600.0

        return max(0.0, age)

    except (ValueError, TypeError):
        return None


def classify_atlas_job(job):
    """
    Classify an ATLAS forced-photometry job.

    Possible results:
        completed
        pending
        failed
    """

    error = job.get("error_msg")
    finished = job.get("finished", False)
    result_url = job.get("result_url")

    if error:
        return "failed"

    if finished:
        if result_url:
            return "completed"
        return "failed"

    return "pending"


def select_atlas_job(jobs, target_name=TARGET_NAME):
    """
    Select an existing ATLAS job for a specified target.

    Target coordinates are read from targets.csv.

    Selection policy:
      1. Pending jobs block duplicate submissions.
      2. The newest failed job blocks automatic retries.
      3. Recent completed jobs are reused.
      4. Older completed jobs are eligible for refresh.

    Returns:
        (job, action)
    """

    target_coords = get_target_coordinates(target_name)

    target_jobs = []

    for job in jobs:

        try:
            job_coords = SkyCoord(
                ra=float(job["ra"]) * u.deg,
                dec=float(job["dec"]) * u.deg,
                frame="icrs"
            )

        except (KeyError, TypeError, ValueError):
            continue

        separation = target_coords.separation(
            job_coords
        ).arcsec

        if separation <= 2.0:
            target_jobs.append(job)

    if not target_jobs:
        return None, "submit"

    # Newest jobs first.
    target_jobs.sort(
        key=lambda job: job.get("timestamp") or "",
        reverse=True
    )

    # Pending jobs prevent duplicate submissions.
    for job in target_jobs:

        if classify_atlas_job(job) == "pending":
            return job, "wait"

    newest_job = target_jobs[0]

    status = classify_atlas_job(newest_job)

    if status == "failed":
        return newest_job, "failed"

    age = job_age_hours(newest_job)

    if age is None:
        return newest_job, "unknown"

    if age < REFRESH_INTERVAL_HOURS:
        return newest_job, "reuse"

    return newest_job, "refresh"


def find_latest_completed_atlas_job(jobs, target_name):
    """
    Find the newest completed ATLAS job for a target.

    This function is used for photometry synchronization,
    independently of submission scheduling.

    Pending and failed jobs are ignored.

    No API requests or submissions are performed.
    """

    target_coords = get_target_coordinates(target_name)

    completed_jobs = []

    for job in jobs:

        if classify_atlas_job(job) != "completed":
            continue

        try:
            job_coords = SkyCoord(
                ra=float(job["ra"]) * u.deg,
                dec=float(job["dec"]) * u.deg,
                frame="icrs"
            )

            separation = target_coords.separation(
                job_coords
            ).arcsec

        except (KeyError, TypeError, ValueError):
            continue

        if separation > 2.0:
            continue

        completed_jobs.append(job)

    if not completed_jobs:
        return None

    completed_jobs.sort(
        key=lambda job: job.get("timestamp") or "",
        reverse=True
    )

    return completed_jobs[0]


def verify_aavso_submission_freshness(target_name):
    """
    Verify AAVSO coverage before an ATLAS submission.

    Requires:
      - An existing, readable AAVSO cache.
      - A valid latest observation timestamp.
      - A successful refresh within 24 hours.
      - A refresh lookback covering the cached
        observation history.

    Returns True only when all checks pass.
    """

    cache_name = target_name.replace(" ", "_")
    cache_file = Path("cache") / f"{cache_name}.csv"

    if not cache_file.exists():
        print(
            f"{target_name}: AAVSO cache unavailable."
        )
        return False

    try:
        df = pd.read_csv(cache_file)

        if df.empty:
            return False

        latest_jd = pd.to_numeric(
            df["jd_dbl"],
            errors="coerce"
        ).max()

        if not math.isfinite(latest_jd):
            return False

        age_days = Time.now().jd - latest_jd

        if not math.isfinite(age_days):
            return False

        if age_days < -1:
            return False

        required_lookback = max(
            30,
            math.ceil(max(0, age_days)) + 2
        )

        return is_refresh_fresh(
            target_name,
            max_age_hours=24,
            minimum_lookback_days=required_lookback,
        )

    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
    ) as exc:

        print(
            f"{target_name}: AAVSO freshness "
            f"verification failed: {exc}"
        )

        return False

def verify_atlas_seasonal_eligibility(target_name):
    """
    Verify that a target is seasonally observable
    from at least one ATLAS site.

    Requires at least one hour of astronomical
    darkness with target altitude >= 30 degrees.

    Returns False if visibility cannot be verified.
    """

    try:
        coords = get_target_coordinates(target_name)

        eligible, hours = atlas_seasonally_eligible(
            coords
        )

    except Exception as exc:

        print(
            f"{target_name}: ATLAS seasonal visibility "
            f"calculation failed: {exc}"
        )

        return False

    if not eligible:

        print(
            f"{target_name}: seasonally unsuitable "
            "for ATLAS monitoring."
        )

        return False

    return True


def submit_atlas_job(
    mjd_min,
    mjd_max,
    target_name=TARGET_NAME
):
    """
    Submit ATLAS forced photometry for a target.

    Every live submission requires a persistent
    ledger reservation before the HTTP POST.

    Returns the created job dictionary on success.
    Does not automatically retry failed submissions.
    """

    # Never reserve or submit during dry runs.
    if DRY_RUN:
        print("DRY RUN: Submission blocked.")
        return None

    # Final AAVSO verification before any
    # submission reservation or HTTP POST.
    if not verify_aavso_submission_freshness(
        target_name
    ):
        print(
            f"ATLAS submission blocked for {target_name}."
        )
        print(
            "AAVSO coverage freshness is not verified."
        )
        return None

    # Final seasonal visibility verification.
    # This prevents direct submissions from
    # bypassing the scheduler's visibility check.
    if not verify_atlas_seasonal_eligibility(
        target_name
    ):
        print(
            f"ATLAS submission blocked for {target_name}."
        )
        print(
            "Target is seasonally unsuitable."
        )
        return None

    # Resolve coordinates before reserving.
    coords = get_target_coordinates(target_name)

    ra = coords.ra.deg
    dec = coords.dec.deg

    # Reserve the request before contacting ATLAS.
    # Ledger errors deliberately propagate, preventing
    # an unrecorded HTTP submission.
    reserved = reserve_submission(
        target_name,
        mjd_min,
        mjd_max,
    )

    if not reserved:
        print(
            f"ATLAS submission blocked for {target_name}."
        )
        print(
            "Existing ledger record requires cooldown "
            "or manual review."
        )
        return None

    url = f"{BASE_URL}/queue/"

    payload = {
        "ra": ra,
        "dec": dec,
        "mjd_min": round(mjd_min, 3),
        "mjd_max": round(mjd_max, 3),
        "send_email": False,
    }

    print("Submitting new ATLAS forced-photometry request...")
    print(f"Target: {target_name}")
    print(f"RA: {ra:.6f}")
    print(f"Dec: {dec:.6f}")
    print(f"MJD range: {mjd_min:.3f} - {mjd_max:.3f}")

    try:
        response = requests.post(
            url,
            headers=HEADERS,
            data=payload,
            timeout=60,
        )

    except requests.RequestException as exc:

        # The server may have received the request.
        # Do not automatically retry.
        update_submission(
            target_name,
            "uncertain",
        )

        print(f"ATLAS connection error: {exc}")
        print(
            "Submission outcome uncertain. "
            "Check the ATLAS queue before retrying."
        )

        return None

    if response.status_code == 201:

        try:
            job = response.json()

        except ValueError:

            update_submission(
                target_name,
                "uncertain",
            )

            print(
                "ATLAS accepted the request, but its "
                "response could not be parsed."
            )
            print("Manual queue review required.")

            return None

        # Require a valid job identifier before
        # recording a confirmed submission.
        job_id = (
            job.get("id")
            if isinstance(job, dict)
            else None
        )

        if (
            isinstance(job_id, bool)
            or not isinstance(job_id, int)
            or job_id <= 0
        ):

            update_submission(
                target_name,
                "uncertain",
            )

            print(
                "ATLAS response has no valid job ID."
            )
            print("Manual queue review required.")

            return None

        update_submission(
            target_name,
            "submitted",
            job_id=job_id,
        )

        print()
        print("ATLAS job submitted successfully.")
        print(f"Target: {target_name}")
        print(f"Job ID: {job_id}")
        print(f"Finished: {job.get('finished')}")
        print(f"Result URL: {job.get('result_url')}")

        return job

    if response.status_code == 429:

        update_submission(
            target_name,
            "failed",
        )

        print("ATLAS rate limit reached.")
        print("Automatic retry blocked.")

        return None

    # Treat unexpected HTTP responses conservatively.
    update_submission(
        target_name,
        "uncertain",
    )

    print(
        f"ATLAS submission returned HTTP "
        f"{response.status_code}"
    )

    print(
        "Submission requires manual review "
        "before another attempt."
    )

    return None



def show_cached_photometry(target_name=TARGET_NAME):
    """
    Report the latest valid cached ATLAS photometry
    for the specified target.

    Does not contact the ATLAS API.
    """

    cached_file = get_latest_cached_photometry(
        target_name
    )

    if cached_file is not None:

        print(f"Target: {target_name}")
        print(f"Cached photometry available: {cached_file}")

        print(
            "Note: Cached data may not represent "
            "recent observations."
        )

    else:

        print(
            f"No valid cached ATLAS photometry "
            f"available for {target_name}."
        )

    return cached_file


def get_outburst_monitoring_targets():
    """
    Return targets eligible for automated
    ATLAS outburst-surveillance requests.
    """

    targets_df = pd.read_csv("targets.csv")

    return [
        name
        for name in targets_df["name"].dropna().astype(str)
        if name not in OUTBURST_MONITORING_EXCLUSIONS
    ]


def choose_next_atlas_request(jobs):
    """
    Select one target eligible for an ATLAS request.

    Uses existing AAVSO priority scores.
    Does not submit any requests.
    """

    targets_df = pd.read_csv("targets.csv")

    candidates = []
    unavailable = []

    for target_name in get_outburst_monitoring_targets():

        row = targets_df.loc[
            targets_df["name"] == target_name
        ].iloc[0]

        cache_name = target_name.replace(" ", "_")
        cache_file = Path("cache") / f"{cache_name}.csv"

        # Do not invent priorities when AAVSO data
        # are unavailable.
        if not cache_file.exists():
            unavailable.append(target_name)
            continue

        try:
            df = pd.read_csv(cache_file)

            if df.empty:
                unavailable.append(target_name)
                continue

            state = evaluate_target(
                df=df,
                tier=int(row["tier"]),
                observable_hours=0
            )

            # Only request ATLAS monitoring when
            # AAVSO coverage is overdue.
            if not state.needs_observation:
                continue

            # Require a recent, successful AAVSO refresh.
            # The lookback must cover the latest cached
            # observation with a two-day overlap.
            required_lookback = max(
                30,
                state.days_since_observation + 2
            )

            if not is_refresh_fresh(
                target_name,
                max_age_hours=24,
                minimum_lookback_days=required_lookback,
            ):
                print(
                    f"{target_name}: AAVSO freshness "
                    "not verified. ATLAS scheduling blocked."
                )
                continue

            # Exclude targets that are currently
            # seasonally unsuitable for ATLAS.
            if not verify_atlas_seasonal_eligibility(
                target_name
            ):
                continue

            job, action = select_atlas_job(
                jobs,
                target_name=target_name
            )

            if action not in ("submit", "refresh"):
                continue

            candidates.append({
                "target": target_name,
                "priority": state.priority_score,
                "action": action,
                "job_id": job["id"] if job else None,
            })

        except Exception as exc:
            print(
                f"WARNING: Cannot evaluate {target_name}: {exc}"
            )
            unavailable.append(target_name)

    candidates.sort(
        key=lambda item: (
            -item["priority"],
            item["target"]
        )
    )

    print()
    print("ATLAS REQUEST SCHEDULER")
    print("=" * 50)

    print(f"Eligible candidates: {len(candidates)}")
    print(f"Unavailable AAVSO assessments: {len(unavailable)}")

    if unavailable:
        print("Targets requiring data review:")
        print(", ".join(unavailable))

    if not candidates:
        print("No eligible ATLAS requests.")
        return None

    selected = candidates[0]

    print()
    print(f"Selected target: {selected['target']}")
    print(f"AAVSO priority: {selected['priority']:.1f}")
    print(f"Required action: {selected['action']}")
    print(f"Previous job: {selected['job_id']}")
    print("DRY RUN: No request submitted.")

    return selected


def run_scheduled_atlas_request(
    jobs,
    mjd_min,
    mjd_max,
    allow_live=False,
):
    """
    Execute one ATLAS scheduler decision.

    Live submission requires:
      DRY_RUN = False
      allow_live = True

    Rechecks the ATLAS queue before submission.
    """

    selected = choose_next_atlas_request(jobs)

    if selected is None:
        print("No ATLAS request selected.")
        return None

    target_name = selected["target"]

    print()
    print("ATLAS SCHEDULED REQUEST")
    print("=" * 50)
    print(f"Target: {target_name}")
    print(f"Priority: {selected['priority']}")
    print(f"Action: {selected['action']}")

    # Independent submission safeguards.
    if DRY_RUN or not allow_live:

        print()
        print("Scheduled submission disabled.")
        print("No ATLAS request submitted.")

        return selected

    # Obtain a fresh queue snapshot.
    print()
    print("Refreshing ATLAS queue before submission...")

    try:
        fresh_jobs = get_existing_jobs()

        if not isinstance(fresh_jobs, list):
            raise ValueError(
                "Invalid ATLAS queue response."
            )

    except Exception as exc:

        print(
            f"WARNING: Cannot refresh ATLAS queue: {exc}"
        )
        print("Submission blocked.")

        return None

    # Recheck the selected target.
    job, fresh_action = select_atlas_job(
        fresh_jobs,
        target_name=target_name,
    )

    print(f"Updated ATLAS action: {fresh_action}")

    if fresh_action not in ("submit", "refresh"):

        print(
            "Target is no longer eligible "
            "for an ATLAS request."
        )
        print("Submission blocked.")

        return None

    # The submission function performs the
    # persistent ledger reservation.
    result = submit_atlas_job(
        mjd_min,
        mjd_max,
        target_name=target_name,
    )

    return result


def main(target_names=None):
    """
    Process ATLAS jobs for multiple targets.

    Initial development version:
      - Retrieves existing jobs once.
      - Matches jobs by target coordinates.
      - Reuses completed photometry.
      - Preserves cached results.
      - Identifies refresh candidates.
      - Never submits new jobs.
    """

    if target_names is None:

        targets_df = pd.read_csv("targets.csv")

        target_names = (
            targets_df["name"]
            .dropna()
            .astype(str)
            .tolist()
        )

    now = current_mjd()

    mjd_min = now - LOOKBACK_DAYS
    mjd_max = now

    print("ATLAS MULTI-TARGET MONITOR")
    print("=" * 50)

    print(f"Targets: {len(target_names)}")
    print(f"MJD interval: {mjd_min:.3f} - {mjd_max:.3f}")
    print("Live submissions: DISABLED")
    print()

    # Retrieve the ATLAS job list once.
    try:
        jobs = get_existing_jobs()

    except (
        requests.RequestException,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:

        print("WARNING: ATLAS API unavailable.")
        print(f"Error: {exc}")
        print("Using available cached photometry.")
        print()

        for target_name in target_names:
            show_cached_photometry(target_name)

        return

    print(f"Existing ATLAS jobs retrieved: {len(jobs)}")
    print()

    results = {}

    for target_name in target_names:

        print("=" * 50)
        print(f"Target: {target_name}")
        print("-" * 50)

        try:

            # Synchronize completed photometry independently
            # of the ATLAS submission decision.
            completed_job = find_latest_completed_atlas_job(
                jobs,
                target_name
            )

            if completed_job is not None:

                output_file = download_atlas_job(
                    completed_job["id"],
                    target_name=target_name
                )

                if output_file is not None:
                    print(
                        f"Completed photometry available: "
                        f"{output_file}"
                    )



            selected_job, action = select_atlas_job(
                jobs,
                target_name=target_name
            )

            results[target_name] = action

            if selected_job is not None:

                status = classify_atlas_job(
                    selected_job
                )

                age = job_age_hours(
                    selected_job
                )

                print(
                    f"Existing job: "
                    f"{selected_job['id']}"
                )

                print(f"Status: {status}")

                if age is not None:
                    print(f"Job age: {age:.2f} hours")

            if action == "wait":

                print("ATLAS job is pending.")
                print("No duplicate request required.")

                show_cached_photometry(
                    target_name
                )

            elif action == "failed":

                print("WARNING: Most recent ATLAS job failed.")
                print("Automatic resubmission blocked.")

                show_cached_photometry(
                    target_name
                )

            elif action == "unknown":

                print("Job timestamp unavailable.")
                print("Automatic resubmission blocked.")

                show_cached_photometry(
                    target_name
                )

            elif action == "reuse":

                print("Existing ATLAS job is reusable.")

                if (
                    classify_atlas_job(selected_job)
                    == "completed"
                ):

                    output_file = download_atlas_job(
                        selected_job["id"],
                        target_name=target_name
                    )

                    if output_file is not None:
                        print(
                            f"Photometry available: "
                            f"{output_file}"
                        )

            elif action == "refresh":

                print(
                    "Existing ATLAS job exceeds "
                    "the refresh interval."
                )

                if (
                    selected_job is not None
                    and classify_atlas_job(selected_job)
                    == "completed"
                ):

                    output_file = download_atlas_job(
                        selected_job["id"],
                        target_name=target_name
                    )

                    if output_file is not None:
                        print(
                            f"Photometry available: "
                            f"{output_file}"
                        )

                print(
                    "DRY RUN: A new ATLAS request "
                    "would be submitted."
                )

            elif action == "submit":

                print("No existing ATLAS job found.")

                show_cached_photometry(
                    target_name
                )

                print(
                    "DRY RUN: A new ATLAS request "
                    "would be submitted."
                )

        except Exception as exc:

            print(
                f"WARNING: ATLAS processing failed "
                f"for {target_name}: {exc}"
            )

            results[target_name] = "error"

            show_cached_photometry(
                target_name
            )

        print()

    print("=" * 50)
    print("ATLAS PROCESSING SUMMARY")
    print("=" * 50)

    for target_name, action in results.items():

        print(
            f"{target_name}: {action}"
        )

    print()
    print("No new ATLAS jobs were submitted.")
    print("AAVSO priorities remain unchanged.")


if __name__ == "__main__":
    main()
