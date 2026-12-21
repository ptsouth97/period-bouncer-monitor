from datetime import datetime, timezone

import requests
import config


# Target configuration
TARGET_NAME = "LL And"
RA = 10.464554
DEC = 26.622512

LOOKBACK_DAYS = 100

# Allow existing jobs to be reused within this tolerance.
REFRESH_TOLERANCE_DAYS = 1.0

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


def main():

    now = current_mjd()

    mjd_min = now - LOOKBACK_DAYS
    mjd_max = now

    print(f"Target: {TARGET_NAME}")
    print(f"Requested interval: {mjd_min:.3f} - {mjd_max:.3f}")
    print(f"Dry run: {DRY_RUN}")
    print()

    jobs = get_existing_jobs()

    matching_job = find_matching_job(
        jobs,
        mjd_min,
        mjd_max,
    )

    if matching_job:

        print("Existing ATLAS job found.")
        print(f"Job ID: {matching_job['id']}")
        print(f"Finished: {matching_job.get('finished')}")
        print(f"Result URL: {matching_job.get('result_url')}")

        return

    print("No matching ATLAS job found.")

    if DRY_RUN:
        print("DRY RUN: A new ATLAS request would be submitted.")
        return

    raise RuntimeError(
        "Live submission is not implemented yet. "
        "No ATLAS request was submitted."
    )


if __name__ == "__main__":
    main()
