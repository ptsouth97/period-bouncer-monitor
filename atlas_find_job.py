from datetime import datetime, timezone

import config
import requests


TARGET_NAME = "LL And"
RA = 10.464554
DEC = 26.622512
LOOKBACK_DAYS = 100

current_mjd = datetime.now(timezone.utc).timestamp() / 86400.0 + 40587.0

mjd_min = current_mjd - LOOKBACK_DAYS
mjd_max = current_mjd

base_url = config.ATLAS_API_URL.rstrip("/")

headers = {
    "Authorization": f"Token {config.ATLAS_API_TOKEN}"
}

# Retrieve all available pages of ATLAS jobs.
all_jobs = []

url = f"{base_url}/queue/"
params = {
    "format": "json",
    "pagesize": 100,
}

while url:
    response = requests.get(
        url,
        headers=headers,
        params=params,
        timeout=30,
    )

    response.raise_for_status()

    data = response.json()

    all_jobs.extend(data.get("results", []))

    url = data.get("next")

    # Subsequent URLs already contain pagination parameters.
    params = None

matching_jobs = []

for job in all_jobs:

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
        and (job_max is None or float(job_max) >= mjd_max)
    )

    if coordinates_match and dates_match:
        matching_jobs.append(job)


print(f"Target: {TARGET_NAME}")
print(f"Requested MJD range: {mjd_min:.3f} - {mjd_max:.3f}")
print()

if matching_jobs:
    for job in matching_jobs:
        print(f"Matching job: {job['id']}")
        print(f"Finished: {job.get('finished')}")
        print(f"Result URL: {job.get('result_url')}")
else:
    print("No existing ATLAS job covers the requested interval.")
