from pathlib import Path

import requests
import config


# ATLAS job previously submitted for LL And
JOB_ID = 5545635

BASE_URL = config.ATLAS_API_URL.rstrip("/")

HEADERS = {
    "Authorization": f"Token {config.ATLAS_API_TOKEN}"
}

# Development-only output directory
OUTPUT_DIR = Path("data/atlas")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def download_atlas_job(job_id):
    """Download photometry from a completed ATLAS job."""

    job_url = f"{BASE_URL}/queue/{job_id}/"

    response = requests.get(
        job_url,
        headers=HEADERS,
        params={"format": "json"},
        timeout=30,
    )

    response.raise_for_status()
    job = response.json()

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

    output_file = OUTPUT_DIR / "LL_And_ATLAS.txt"

    output_file.write_bytes(response.content)

    print(f"Download complete: {output_file}")
    print(f"File size: {output_file.stat().st_size:,} bytes")

    return output_file


if __name__ == "__main__":
    download_atlas_job(JOB_ID)
