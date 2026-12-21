from datetime import datetime, timezone, timedelta
from pathlib import Path
import math
from statistics import median

from atlas_test import get_latest_cached_photometry


LOOKBACK_DAYS = 100

# Preliminary quality criteria
MAX_CHI_N = 3.0
DETECTION_SNR = 5.0


def current_mjd():
    return (
        datetime.now(timezone.utc).timestamp() / 86400.0
        + 40587.0
    )


def mjd_to_datetime(mjd):
    return datetime(1858, 11, 17, tzinfo=timezone.utc) + timedelta(
        days=mjd
    )


def load_atlas_photometry(path):
    """Read ATLAS forced-photometry measurements."""

    observations = []

    with Path(path).open("r", encoding="utf-8") as file:

        for line in file:

            if not line.strip() or line.startswith("#"):
                continue

            columns = line.split()

            if len(columns) != 19:
                continue

            try:
                observation = {
                    "mjd": float(columns[0]),
                    "flux": float(columns[3]),
                    "flux_error": float(columns[4]),
                    "filter": columns[5],
                    "err": int(columns[6]),
                    "chi_n": float(columns[7]),
                    "mag5sig": float(columns[16]),
                }

            except ValueError:
                continue

            observations.append(observation)

    return observations


def analyze_photometry(observations):

    now = current_mjd()
    cutoff = now - LOOKBACK_DAYS

    recent = [
        obs for obs in observations
        if cutoff <= obs["mjd"] <= now
    ]

    usable = [
        obs for obs in recent
        if (
            obs["err"] == 0
            and math.isfinite(obs["flux"])
            and math.isfinite(obs["flux_error"])
            and obs["flux_error"] > 0
            and math.isfinite(obs["chi_n"])
            and 0 <= obs["chi_n"] <= MAX_CHI_N
        )
    ]

    detections = [
        obs for obs in usable
        if obs["flux"] / obs["flux_error"] >= DETECTION_SNR
    ]

    print("ATLAS PHOTOMETRY ANALYSIS")
    print("=" * 45)

    print(f"Total observations: {len(observations)}")
    print(f"Observations in last 100 days: {len(recent)}")
    print(f"Usable observations: {len(usable)}")

    print()

    for filter_name in ("c", "o"):

        filter_obs = [
            obs for obs in usable
            if obs["filter"] == filter_name
        ]

        print(
            f"Usable {filter_name}-filter observations: "
            f"{len(filter_obs)}"
        )

    print()

    nights = {
        int(obs["mjd"])
        for obs in usable
    }

    print(f"Usable observing nights: {len(nights)}")

    if recent:
        latest = max(obs["mjd"] for obs in recent)

        print(
            "Latest observation: "
            f"{mjd_to_datetime(latest).isoformat()}"
        )

        print(f"Days since observation: {now - latest:.2f}")

    if usable:
        latest_usable = max(obs["mjd"] for obs in usable)

        print(
            "Latest usable observation: "
            f"{mjd_to_datetime(latest_usable).isoformat()}"
        )

        print(
            f"Days since usable observation: "
            f"{now - latest_usable:.2f}"
        )

    print()

    print(
        f"Significant positive detections "
        f"(SNR >= {DETECTION_SNR:.0f}): {len(detections)}"
    )

    for obs in detections:
        snr = obs["flux"] / obs["flux_error"]

        print(
            f"MJD {obs['mjd']:.6f} "
            f"Filter {obs['filter']} "
            f"SNR {snr:.2f}"
        )


def analyze_survey_depth(observations):
    """
    Analyze ATLAS 5-sigma limiting magnitudes.

    Uses preliminary quality cuts and a rolling
    100-day observation window.
    """

    now = current_mjd()
    cutoff = now - LOOKBACK_DAYS

    usable = [
        obs for obs in observations
        if (
            cutoff <= obs["mjd"] <= now
            and obs["err"] == 0
            and math.isfinite(obs["flux"])
            and math.isfinite(obs["flux_error"])
            and obs["flux_error"] > 0
            and math.isfinite(obs["chi_n"])
            and 0 <= obs["chi_n"] <= MAX_CHI_N
            and math.isfinite(obs["mag5sig"])
            and obs["mag5sig"] > 0
        )
    ]

    thresholds = [17.0, 18.0, 19.0]

    print()
    print("ATLAS SURVEY-DEPTH ANALYSIS")
    print("=" * 45)

    for filter_name in ("c", "o"):

        filter_obs = [
            obs for obs in usable
            if obs["filter"] == filter_name
        ]

        print()
        print(f"Filter: {filter_name}")
        print("-" * 45)

        if not filter_obs:
            print("No usable observations.")
            continue

        depths = [
            obs["mag5sig"]
            for obs in filter_obs
        ]

        print(f"Usable observations: {len(filter_obs)}")
        print(f"Median 5-sigma limit: {median(depths):.2f}")
        print(f"Shallowest limit: {min(depths):.2f}")
        print(f"Deepest limit: {max(depths):.2f}")

        print()

        for threshold in thresholds:

            deep_obs = [
                obs for obs in filter_obs
                if obs["mag5sig"] >= threshold
            ]

            nights = {
                int(obs["mjd"])
                for obs in deep_obs
            }

            print(f"Limiting magnitude >= {threshold:.1f}")
            print(f"  Observations: {len(deep_obs)}")
            print(f"  Observing nights: {len(nights)}")

            if deep_obs:

                latest = max(
                    obs["mjd"]
                    for obs in deep_obs
                )

                latest_date = mjd_to_datetime(latest)

                print(
                    f"  Latest: "
                    f"{latest_date.strftime('%Y-%m-%d %H:%M UTC')}"
                )

                print(
                    f"  Days since: {now - latest:.2f}"
                )

            else:
                print("  No observations reached this depth.")

            print()


def main():

    photometry_file = get_latest_cached_photometry()

    if photometry_file is None:
        print("No cached ATLAS photometry available.")
        return

    print(f"Using: {photometry_file}")
    print()

    observations = load_atlas_photometry(photometry_file)

    analyze_photometry(observations)
    analyze_survey_depth(observations)


if __name__ == "__main__":
    main()
