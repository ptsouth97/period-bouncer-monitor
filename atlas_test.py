"""
Reusable ATLAS forced-photometry downloader.

Supports any target listed in targets.csv.

Downloads completed ATLAS jobs and maintains
target-specific cached photometry.

Does not submit new ATLAS jobs.
"""

import argparse
import re
from pathlib import Path

import pandas as pd
import requests

from astropy.coordinates import SkyCoord
import astropy.units as u

import config


BASE_URL = config.ATLAS_API_URL.rstrip("/")

HEADERS = {
    "Authorization": f"Token {config.ATLAS_API_TOKEN}"
}

OUTPUT_DIR = Path("data/atlas")

COORDINATE_TOLERANCE_ARCSEC = 2.0


def target_filename(target_name):
    """Convert a target name into a safe filename prefix."""

    return re.sub(
        r"[^A-Za-z0-9_-]+",
        "_",
        target_name.strip()
    ).strip("_")


def get_target_coordinates(target_name):
    """Retrieve target coordinates from targets.csv."""

    targets = pd.read_csv("targets.csv")

    matching = targets[
        targets["name"] == target_name
    ]

    if matching.empty:
        raise ValueError(
            f"Target not found in targets.csv: {target_name}"
        )

    target = matching.iloc[0]

    coords = SkyCoord(
        ra=str(target["ra"]),
        dec=str(target["dec"]),
        unit=(u.hourangle, u.deg),
        frame="icrs"
    )

    return coords


def valid_atlas_file(path):
    """Perform basic validation of an ATLAS photometry file."""

    path = Path(path)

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
    Return the highest-job-ID valid cached file
    for the specified target.

    The default preserves compatibility with
    existing LL And development scripts.
    """

    prefix = target_filename(target_name)

    pattern = f"{prefix}_ATLAS_*.txt"

    cached_files = []

    for path in OUTPUT_DIR.glob(pattern):

        if not valid_atlas_file(path):
            continue

        try:
            job_id = int(
                path.stem.rsplit("_", 1)[-1]
            )
        except ValueError:
            continue

        cached_files.append((job_id, path))

    if not cached_files:
        return None

    cached_files.sort(
        key=lambda item: item[0],
        reverse=True
    )

    return cached_files[0][1]


def download_atlas_job(job_id, target_name="LL And"):
    """
    Download a completed ATLAS job.

    Verifies target coordinates before saving.

    Existing valid cached files are reused.

    The default target preserves compatibility
    with the existing atlas_submit.py.
    """

    job_id = int(job_id)

    prefix = target_filename(target_name)

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    output_file = (
        OUTPUT_DIR /
        f"{prefix}_ATLAS_{job_id}.txt"
    )

    # Reuse existing cached photometry.
    if valid_atlas_file(output_file):

        print(
            f"Using cached ATLAS photometry: "
            f"{output_file}"
        )

        return output_file

    # Retrieve ATLAS job information.
    job_url = f"{BASE_URL}/queue/{job_id}/"

    response = requests.get(
        job_url,
        headers=HEADERS,
        params={"format": "json"},
        timeout=30
    )

    response.raise_for_status()

    job = response.json()

    # Verify the requested target.
    target_coords = get_target_coordinates(
        target_name
    )

    job_coords = SkyCoord(
        ra=float(job["ra"]) * u.deg,
        dec=float(job["dec"]) * u.deg,
        frame="icrs"
    )

    separation = target_coords.separation(
        job_coords
    ).arcsec

    if separation > COORDINATE_TOLERANCE_ARCSEC:

        raise ValueError(
            f"ATLAS job {job_id} does not match "
            f"{target_name}. "
            f"Separation: {separation:.2f} arcsec."
        )

    print(f"Target: {target_name}")
    print(f"ATLAS job: {job_id}")
    print(f"Coordinate separation: {separation:.2f} arcsec")

    # Check processing status.
    if job.get("error_msg"):

        print(
            f"ATLAS job failed: "
            f"{job['error_msg']}"
        )

        return None

    if not job.get("finished"):

        print(
            f"ATLAS job {job_id} is still processing."
        )

        return None

    result_url = job.get("result_url")

    if not result_url:

        print(
            "ATLAS job completed but no result "
            "URL is available."
        )

        return None

    # Download photometry.
    print(f"Downloading ATLAS job {job_id}...")

    response = requests.get(
        result_url,
        headers=HEADERS,
        timeout=120
    )

    response.raise_for_status()

    temporary_file = output_file.with_suffix(".tmp")

    try:

        temporary_file.write_bytes(
            response.content
        )

        if not valid_atlas_file(temporary_file):

            raise RuntimeError(
                "Downloaded ATLAS photometry "
                "failed validation."
            )

        temporary_file.replace(
            output_file
        )

    finally:

        temporary_file.unlink(
            missing_ok=True
        )

    print(f"Download complete: {output_file}")

    print(
        f"File size: "
        f"{output_file.stat().st_size:,} bytes"
    )

    return output_file


def main():

    parser = argparse.ArgumentParser(
        description="Download ATLAS photometry for a target."
    )

    parser.add_argument(
        "target",
        help="Target name as listed in targets.csv"
    )

    parser.add_argument(
        "job_id",
        type=int,
        help="Existing ATLAS forced-photometry job ID"
    )

    args = parser.parse_args()

    download_atlas_job(
        job_id=args.job_id,
        target_name=args.target
    )


if __name__ == "__main__":
    main()
