from datetime import datetime, timezone
from atlas_test import (
    download_atlas_job,
    get_latest_cached_photometry,
)

import requests
import config


# Target configuration
TARGET_NAME = "LL And"
RA = 10.464554
DEC = 26.622512

LOOKBACK_DAYS = 100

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


def select_atlas_job(jobs):
    """
    Select the relevant ATLAS job for the target.

    Priority:
      1. Pending jobs block duplicate submissions.
      2. The newest failed job blocks automatic retries.
      3. The newest completed job is reusable within
         the refresh interval.
      4. Older completed jobs are eligible for refresh.

    Returns:
        (job, action)
    """

    target_jobs = []

    for job in jobs:
        try:
            job_ra = float(job["ra"])
            job_dec = float(job["dec"])
        except (KeyError, TypeError, ValueError):
            continue

        if (
            abs(job_ra - RA) < 0.00001
            and abs(job_dec - DEC) < 0.00001
        ):
            target_jobs.append(job)

    if not target_jobs:
        return None, "submit"

    # Newest jobs first.
    target_jobs.sort(
        key=lambda job: job.get("timestamp") or "",
        reverse=True,
    )

    # Never submit while a job is processing.
    for job in target_jobs:
        if classify_atlas_job(job) == "pending":
            return job, "wait"

    newest_job = target_jobs[0]
    status = classify_atlas_job(newest_job)

    if status == "failed":
        return newest_job, "failed"

    age = job_age_hours(newest_job)

    # Missing timestamps must not trigger submissions.
    if age is None:
        return newest_job, "unknown"

    if age < REFRESH_INTERVAL_HOURS:
        return newest_job, "reuse"

    return newest_job, "refresh"


def submit_atlas_job(mjd_min, mjd_max):
    """
    Submit a new ATLAS forced-photometry request.

    Returns the created job dictionary on success.
    Does not automatically retry failed submissions.
    """

    if DRY_RUN:
        print("DRY RUN: Submission blocked.")
        return None

    url = f"{BASE_URL}/queue/"

    payload = {
        "ra": RA,
        "dec": DEC,
        "mjd_min": round(mjd_min, 3),
        "mjd_max": round(mjd_max, 3),
        "send_email": False,
    }

    print("Submitting new ATLAS forced-photometry request...")
    print(f"Target: {TARGET_NAME}")
    print(f"RA: {RA}")
    print(f"Dec: {DEC}")
    print(f"MJD range: {mjd_min:.3f} - {mjd_max:.3f}")

    try:
        response = requests.post(
            url,
            headers=HEADERS,
            data=payload,
            timeout=60,
        )

    except requests.Timeout:
        print(
            "ATLAS request timed out. The server may have "
            "accepted the job. Check the queue before retrying."
        )
        return None

    except requests.RequestException as exc:
        print(f"ATLAS connection error: {exc}")
        return None

    if response.status_code == 201:

        try:
            job = response.json()
        except ValueError:
            print(
                "ATLAS accepted the request, but its response "
                "could not be parsed. Check the queue."
            )
            return None

        print()
        print("ATLAS job submitted successfully.")
        print(f"Job ID: {job.get('id')}")
        print(f"Finished: {job.get('finished')}")
        print(f"Result URL: {job.get('result_url')}")

        return job

    if response.status_code == 429:
        print("ATLAS rate limit reached. No automatic retry.")
        return None

    print(f"ATLAS submission returned HTTP {response.status_code}")
    print("Check the ATLAS queue before attempting another submission.")

    return None


def show_cached_photometry():
    """Report the latest available cached ATLAS photometry."""

    cached_file = get_latest_cached_photometry()

    if cached_file is not None:
        print(f"Cached photometry available: {cached_file}")
        print("Note: Cached data may not represent recent observations.")
    else:
        print("No valid cached ATLAS photometry available.")


def main():

    now = current_mjd()

    mjd_min = now - LOOKBACK_DAYS
    mjd_max = now

    print(f"Target: {TARGET_NAME}")
    print(f"Requested interval: {mjd_min:.3f} - {mjd_max:.3f}")
    print(f"Dry run: {DRY_RUN}")
    print()

    try:
        jobs = get_existing_jobs()

    except requests.RequestException as exc:
        print()
        print("WARNING: ATLAS API unavailable.")
        print(f"Connection error: {exc}")
        print("No new ATLAS request will be submitted.")

        show_cached_photometry()
        return

    except (ValueError, KeyError, TypeError) as exc:
        print()
        print("WARNING: Invalid ATLAS API response.")
        print(f"Error: {exc}")
        print("No new ATLAS request will be submitted.")

        show_cached_photometry()
        return

    selected_job, action = select_atlas_job(jobs)
    

    if selected_job:
        status = classify_atlas_job(selected_job)
        age = job_age_hours(selected_job)

        print(f"Existing job: {selected_job['id']}")
        print(f"Status: {status}")
        print(f"Submitted: {selected_job.get('timestamp')}")

        if age is not None:
            print(f"Job age: {age:.2f} hours")

        print()

    if action == "wait":
        print("ATLAS job is pending.")
        print("No duplicate request will be submitted.")
        show_cached_photometry()
        return

    if action == "failed":
        print("WARNING: Most recent ATLAS job failed.")
        print(f"Error: {selected_job.get('error_msg')}")
        print("Automatic resubmission blocked.")
        show_cached_photometry()
        return

    if action == "unknown":
        print("Job timestamp unavailable.")
        print("Automatic resubmission blocked.")
        return

    if action == "reuse":
        print("Existing ATLAS job is within the refresh interval.")
        print("No new request required.")

        job_id = selected_job["id"]

        if classify_atlas_job(selected_job) == "completed":
            print()
            print("Retrieving completed ATLAS photometry...")

            try:
                output_file = download_atlas_job(job_id)

                if output_file:
                    print(f"Photometry available: {output_file}")

            except Exception as exc:
                print(f"ATLAS download failed: {exc}")
                print("Existing AAVSO monitoring is unaffected.")

        return

    if action == "refresh":
        print("Existing ATLAS job exceeds the refresh interval.")
        print("A new request is eligible for submission.")
        show_cached_photometry()

    elif action == "submit":
        print("No previous ATLAS job found.")
        print("A new request is eligible for submission.")

    print()

    if DRY_RUN:
        print("DRY RUN: A new ATLAS request would be submitted.")
        return

    new_job = submit_atlas_job(mjd_min, mjd_max)

    if new_job is not None:
        print()
        print(f"New ATLAS job created: {new_job.get('id')}")
    else:
        print()
        print("No confirmed new job.")
        print("Check the ATLAS queue before retrying.")


if __name__ == "__main__":
    main()
