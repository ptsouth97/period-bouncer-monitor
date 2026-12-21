from pathlib import Path

import requests
import config


# Existing LL And test job
JOB_ID = 5545635

BASE_URL = config.ATLAS_API_URL.rstrip("/")

HEADERS = {
    "Authorization": f"Token {config.ATLAS_API_TOKEN}"
}

# Development-only output directory
OUTPUT_DIR = Path("data/atlas")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def valid_atlas_file(path):
    """Check whether a cached ATLAS photometry file is usable."""

    if not path.is_file():
        return False

    if path.stat().st_size == 0:
        return False

    try:
        with path.open("r", encoding="utf-8") as file:
            header = file.readline().strip()
            first_data_line = file.readline().strip()

        if not header.startswith("###MJD"):
            return False

        if not first_data_line:
            return False

        columns = first_data_line.split()

        if len(columns) != 19:
            return False

        float(columns[0])

        return True

    except (OSError, UnicodeError, ValueError):
        return False


def get_latest_cached_photometry(target_name="LL_And"):
    """
    Return the newest valid cached ATLAS photometry file.

    Files are selected by ATLAS job ID.
    """

    pattern = f"{target_name}_ATLAS_*.txt"

    cached_files = []

    for path in OUTPUT_DIR.glob(pattern):

        if not valid_atlas_file(path):
            continue

        try:
            job_id = int(path.stem.rsplit("_", 1)[-1])
        except ValueError:
            continue

        cached_files.append((job_id, path))

    if not cached_files:
        return None

    cached_files.sort(reverse=True)

    return cached_files[0][1]


def download_atlas_job(job_id):
    """
    Download completed ATLAS photometry.

    Uses job-specific filenames and reuses valid cached files.
    """

    output_file = OUTPUT_DIR / f"LL_And_ATLAS_{job_id}.txt"

    # Check the local cache before contacting ATLAS.
    if valid_atlas_file(output_file):
        print(f"Using cached ATLAS photometry: {output_file}")
        return output_file

    job_url = f"{BASE_URL}/queue/{job_id}/"

    response = requests.get(
        job_url,
        headers=HEADERS,
        params={"format": "json"},
        timeout=30,
    )

    response.raise_for_status()
    job = response.json()

    if job.get("error_msg"):
        print(f"ATLAS job failed: {job['error_msg']}")
        return None

    if not job.get("finished"):
        print(f"ATLAS job {job_id} is not finished.")
        return None

    result_url = job.get("result_url")

    if not result_url:
        print("Job finished but no result URL is available.")
        return None

    print(f"Downloading ATLAS job {job_id}...")

    response = requests.get(
        result_url,
        headers=HEADERS,
        timeout=120,
    )

    response.raise_for_status()

    # Write to a temporary file first.
    temporary_file = output_file.with_suffix(".tmp")

    try:
        temporary_file.write_bytes(response.content)

        if not valid_atlas_file(temporary_file):
            print("Downloaded ATLAS file failed validation.")
            return None

        # Replace the destination only after validation.
        temporary_file.replace(output_file)

    finally:
        temporary_file.unlink(missing_ok=True)

    print(f"Download complete: {output_file}")
    print(f"File size: {output_file.stat().st_size:,} bytes")

    return output_file


if __name__ == "__main__":
    download_atlas_job(JOB_ID)
