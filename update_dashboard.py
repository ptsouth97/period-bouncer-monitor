import requests
import pandas as pd
import matplotlib.pyplot as plt
import os
from datetime import datetime, timezone, timedelta
from astropy.time import Time
import time
import math
from datetime import datetime
import config
from config import (
    API_TOKEN,
    EMAIL_SENDER,
    EMAIL_PASSWORD,
    EMAIL_RECIPIENT
)
from visibility import get_visibility_metrics
from weather import (
    get_weather_forecast,
    cloud_quality
)
from emailer import (
    send_summary_email
)
from synopsis import (
    create_target_page
)
from priority import (
    evaluate_target,
    observation_threshold
)
from contextlib import contextmanager

from aavso_cache_lock import (
    merge_aavso_cache,
)

from aavso_refresh_status import (
    begin_refresh,
    finish_refresh,
    ROUTINE_STATUS_FILE,
    calculate_routine_recovery_lookback,
    record_routine_coverage_gap,
    read_status,
    STATUS_FILE,
)

from aavso_recovery_obligations import (
    read_obligations,
)


headers = {
    "Authorization": f"Token {API_TOKEN}"
}

os.makedirs("dashboard/plots", exist_ok=True)

os.makedirs(
    "dashboard/targets",
    exist_ok=True
)

os.makedirs("cache", exist_ok=True)

targets_df = pd.read_csv("targets.csv")

observatories = pd.read_csv(
    "observatories.csv"
)

targets = targets_df["name"].tolist()

# Targets whose AAVSO updates failed during this run.
aavso_failed_targets = set()

# Run-wide AAVSO rate-limit circuit breaker.
# Once activated, further AAVSO requests are blocked
# until the next dashboard execution.
aavso_rate_limit_blocked = False


def get_aavso_data(target, days=100):
    """
    Download AAVSO photometry for the last 'days' days.
    Returns a pandas DataFrame.
    """
    global aavso_rate_limit_blocked

    if aavso_rate_limit_blocked:
        raise requests.HTTPError(
            f"AAVSO requests blocked for {target}: "
            "rate-limit circuit breaker active."
        )

    end_date = datetime.now(timezone.utc).date()
    start_date = end_date - timedelta(days=days)

    base_url = "https://api.aavso.org/v2/api/observations/photometry/"

    params = {
        "target": target,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat()
    }

    results = []
    url = base_url

    while url:

        max_retries = 3
        retry_count = 0

        while True:

            response = requests.get(
                url,
                headers=headers,
                params=params if url == base_url else None,
                timeout=30
            )

            if response.status_code != 429:
                break

            retry_count += 1

            if retry_count >= max_retries:

                aavso_rate_limit_blocked = True

                print(
                    "WARNING: AAVSO rate-limit "
                    "circuit breaker activated."
                )

                raise requests.HTTPError(
                    f"AAVSO rate limit exceeded for {target} "
                    f"after {max_retries} attempts.",
                    response=response
                )

            retry_after = response.headers.get("Retry-After")

            try:
                wait_seconds = (
                    max(1, min(float(retry_after), 120))
                    if retry_after is not None
                    else 60
                )
            except ValueError:
                wait_seconds = 60

            print(
                f"{target}: rate limited. "
                f"Waiting {wait_seconds:g} seconds "
                f"(attempt {retry_count}/{max_retries})."
            )

            time.sleep(wait_seconds)

        response.raise_for_status()
        data = response.json()

        results.extend(data["results"])

        print(
            f"{target}: {len(results)} / {data['count']} observations"
        )

        url = data["next"]

        # Respect AAVSO limits
        if url:
            time.sleep(10)

    df = pd.DataFrame(results)

    if len(df) == 0:
        return df

    # Clean up numeric columns
    for col in ["jd_dbl", "magnitude", "uncertainty"]:
        if col in df.columns:
            df[col] = pd.to_numeric(
                df[col],
                errors="coerce"
            )

    return df


@contextmanager
def tracked_aavso_refresh(
    target,
    lookback_days,
    status_path=None,
):
    """
    Track an AAVSO refresh attempt.

    Records pending before retrieval.

    Success must be explicitly confirmed after
    retrieval and cache handling are complete.

    Otherwise, the attempt is recorded as failed.

    An optional status_path allows routine
    monitoring and ATLAS verification to use
    independent persistent status files.
    """

    if status_path is None:
        attempt_id = begin_refresh(
            target,
            lookback_days,
        )
    else:
        attempt_id = begin_refresh(
            target,
            lookback_days,
            path=status_path,
        )

    completed = False

    def mark_success():
        nonlocal completed
        completed = True

    try:
        yield mark_success

    except BaseException:
        raise

    finally:

        effective_status_path = (
            STATUS_FILE
            if status_path is None
            else status_path
        )

        try:

            finish_refresh(
                target,
                attempt_id,
                success=completed,
                path=effective_status_path,
            )

        except ValueError as exc:

            # Only the known supersession error
            # may be handled without propagation.
            #
            # All other status validation errors
            # must remain fail-closed.
            if str(exc) != (
                "Unknown or superseded refresh attempt"
            ):
                raise

            # An overlapping refresh may have
            # replaced this attempt's status record.
            #
            # Verify supersession rather than
            # suppressing arbitrary status errors.
            current_record = read_status(
                effective_status_path
            ).get(target)

            if (
                current_record is None
                or current_record.get("attempt_id")
                == attempt_id
            ):

                raise

            print(
                f"INFO: {target}: AAVSO refresh "
                "status superseded by a newer attempt."
            )



def tracked_routine_aavso_refresh(
    target,
    lookback_days,
):
    """
    Track routine AAVSO synchronization separately
    from ATLAS pre-submission verification.
    """

    return tracked_aavso_refresh(
        target,
        lookback_days,
        status_path=ROUTINE_STATUS_FILE,
    )


def valid_aavso_observation_ids(df):
    """
    Validate AAVSO observation IDs.

    Empty API responses are valid.

    Nonempty responses require unique,
    positive integer observation IDs.
    """

    if not isinstance(df, pd.DataFrame):
        return False

    if df.empty:
        return True

    if "id" not in df.columns:
        return False

    ids = pd.to_numeric(
        df["id"],
        errors="coerce"
    )

    if not ids.notna().all():
        return False

    if not (ids > 0).all():
        return False

    if not (ids % 1 == 0).all():
        return False

    if ids.duplicated().any():
        return False

    return True


def update_cached_data(
    target,
    cache_file,
    verify_for_atlas=False,
    bounded_monitoring=False,
):
    """
    Retrieve and update cached AAVSO photometry.

    Routine mode:
      - Uses short lookback intervals.
      - Records routine refresh status.

    ATLAS verification mode:
      - Requires broader historical coverage.
      - Records ATLAS verification status.
      - Must not skip retrieval merely because
        cached observations are dated today.

    Both modes preserve existing cached data
    when retrieval or validation fails.
    """
    # Bounded monitoring must never substitute
    # for historical ATLAS verification.
    if bounded_monitoring and verify_for_atlas:
        raise ValueError(
            "Bounded monitoring cannot be combined "
            "with ATLAS verification."
        )

    # The bounded-monitoring implementation
    # currently supports populated caches only.
    #
    # Empty caches use a separate retrieval path
    # that must not bypass authorization.
    if bounded_monitoring:

        if not os.path.exists(cache_file):
            raise ValueError(
                f"{target}: Bounded monitoring requires "
                "an existing populated cache."
            )

        try:
            bounded_cache = pd.read_csv(
                cache_file
            )

        except (
            OSError,
            pd.errors.EmptyDataError,
            pd.errors.ParserError,
        ) as exc:
            raise ValueError(
                f"{target}: Bounded monitoring cache "
                "cannot be read."
            ) from exc

        if bounded_cache.empty:
            raise ValueError(
                f"{target}: Bounded monitoring cannot "
                "use an empty cache."
            )

    print(
        f"Using cache file: {cache_file}"
    )

    if verify_for_atlas:

        if not os.path.exists(cache_file):
            raise ValueError(
                f"{target}: ATLAS verification requires "
                "an existing AAVSO cache."
            )

        try:
            verification_df = pd.read_csv(
                cache_file
            )

        except (
            OSError,
            pd.errors.EmptyDataError,
        ) as exc:
            raise ValueError(
                f"{target}: AAVSO cache cannot "
                "be verified."
            ) from exc

        if verification_df.empty:
            raise ValueError(
                f"{target}: AAVSO cache is empty."
            )

        if not valid_aavso_observation_ids(
            verification_df
        ):
            raise ValueError(
                f"{target}: Invalid cached "
                "AAVSO observation IDs."
            )

    if not os.path.exists(cache_file):

        print(
            f"No cache for {target}, "
            f"performing full download"
        )

        with tracked_routine_aavso_refresh(
            target,
            100
        ) as mark_success:

            try:
                df = get_aavso_data(target)

            except requests.RequestException as exc:
                aavso_failed_targets.add(target)

                print(
                    f"WARNING: AAVSO unavailable for {target}"
                )
                print(f"Reason: {exc}")
                print("No cached observations available.")

                return pd.DataFrame(
                    columns=["jd_dbl", "magnitude"]
                )

            if not valid_aavso_observation_ids(df):

                aavso_failed_targets.add(target)

                print(
                    f"WARNING: Invalid AAVSO observation "
                    f"IDs for {target}."
                )

                print(
                    "No cache created. "
                    "Downloaded observations rejected."
                )

                return pd.DataFrame(
                    columns=["jd_dbl", "magnitude"]
                )

            # Merge under the cache lock so another
            # process cannot lose its observations.
            #
            # Empty responses also initialize or
            # repair an unreadable empty cache.
            try:

                cache_df = merge_aavso_cache(
                    cache_file,
                    df,
                    valid_aavso_observation_ids,
                )

            except (
                OSError,
                ValueError,
                pd.errors.ParserError,
            ) as exc:

                aavso_failed_targets.add(target)

                print(
                    f"WARNING: AAVSO cache update "
                    f"failed for {target}."
                )

                print(f"Reason: {exc}")

                return pd.DataFrame(
                    columns=["jd_dbl", "magnitude"]
                )

            # Confirm success only after the
            # cache has been written.
            mark_success()

            return cache_df


    try:

        cached_df = pd.read_csv(
            cache_file
        )

    except pd.errors.EmptyDataError:

        print(
            f"Empty cache file for {target}, "
            f"rebuilding cache"
        )

        with tracked_routine_aavso_refresh(
            target,
            100
        ) as mark_success:

            try:
                df = get_aavso_data(target)

            except requests.RequestException as exc:
                aavso_failed_targets.add(target)

                print(
                    f"WARNING: AAVSO unavailable for {target}"
                )
                print(f"Reason: {exc}")
                print("Existing empty cache preserved.")

                return pd.DataFrame(
                    columns=["jd_dbl", "magnitude"]
                )

            if not valid_aavso_observation_ids(df):

                aavso_failed_targets.add(target)

                print(
                    f"WARNING: Invalid AAVSO observation "
                    f"IDs for {target}."
                )

                print(
                    "Existing empty cache preserved. "
                    "Downloaded observations rejected."
                )

                return pd.DataFrame(
                    columns=["jd_dbl", "magnitude"]
                )

            # Merge under the cache lock so another
            # process cannot lose its observations.
            #
            # Empty responses also initialize or
            # repair an unreadable empty cache.
            try:

                cache_df = merge_aavso_cache(
                    cache_file,
                    df,
                    valid_aavso_observation_ids,
                )

            except (
                OSError,
                ValueError,
                pd.errors.ParserError,
            ) as exc:

                aavso_failed_targets.add(target)

                print(
                    f"WARNING: AAVSO cache update "
                    f"failed for {target}."
                )

                print(f"Reason: {exc}")

                return pd.DataFrame(
                    columns=["jd_dbl", "magnitude"]
                )

            # Confirm success only after
            # cache handling is complete.
            mark_success()

            return cache_df

    if len(cached_df) == 0:

        print(
            f"{target}: empty cache, "
            f"checking for updates"
        )

        with tracked_routine_aavso_refresh(
            target,
            30
        ) as mark_success:

            try:
                new_df = get_aavso_data(
                    target,
                    days=30
                )

            except requests.RequestException as exc:
                aavso_failed_targets.add(target)

                print(
                    f"WARNING: AAVSO unavailable for {target}"
                )
                print(f"Reason: {exc}")
                print("Preserving existing empty cache.")

                return cached_df

            if not valid_aavso_observation_ids(new_df):

                aavso_failed_targets.add(target)

                print(
                    f"WARNING: Invalid AAVSO observation "
                    f"IDs for {target}."
                )

                print(
                    "Existing empty cache preserved. "
                    "Downloaded observations rejected."
                )

                return cached_df

            try:

                cache_df = merge_aavso_cache(
                    cache_file,
                    new_df,
                    valid_aavso_observation_ids,
                )

            except (
                OSError,
                ValueError,
                pd.errors.ParserError,
            ) as exc:

                aavso_failed_targets.add(target)

                print(
                    f"WARNING: AAVSO cache update "
                    f"failed for {target}."
                )

                print(f"Reason: {exc}")

                print(
                    "Existing cached observations preserved."
                )

                return cached_df

            # A successful API response with zero
            # observations is still a valid refresh.
            mark_success()

            return cache_df

    latest_jd = (
        cached_df["jd_dbl"]
        .max()
    )

    print(
        f"Latest cached JD: {latest_jd}"
    )

    latest_date = Time(
        latest_jd,
        format="jd"
    ).datetime.date()

    end_date = (
        datetime.now(
            timezone.utc
        ).date()
    )

    if verify_for_atlas:

        age_days = (
            Time.now().jd - latest_jd
        )

        lookback_days = max(
            30,
            math.ceil(max(0, age_days)) + 2
        )

    else:

        # Calculate routine synchronization recovery
        # from the last successful AAVSO refresh.
        #
        # Normal synchronization uses two days.
        # Interrupted synchronization may require
        # up to 30 days of historical recovery.
        recovery_decision = (
            calculate_routine_recovery_lookback(
                target
            )
        )

        lookback_days = recovery_decision[
            "lookback_days"
        ]

        # Explicit opt-in bounded monitoring.
        #
        # This permits recent monitoring without
        # claiming that initial historical recovery
        # has been completed.
        #
        # Historical ATLAS verification remains
        # independent of this mechanism.
        if bounded_monitoring:

            try:
                obligations = read_obligations()

                obligation = obligations.get(target)

                if (
                    obligation is None
                    or obligation["recovery_pending"]
                    is not True
                ):
                    raise ValueError(
                        "No pending initial recovery "
                        "obligation exists."
                    )

                if target != "MM Hya":
                    raise ValueError(
                        "Bounded monitoring is currently "
                        "restricted to MM Hya."
                    )

                lookback_days = 2

                print(
                    f"{target}: bounded routine "
                    "monitoring enabled."
                )

                print(
                    f"{target}: initial historical "
                    "recovery remains pending."
                )

            except (
                OSError,
                ValueError,
            ) as exc:

                aavso_failed_targets.add(target)

                print(
                    f"WARNING: {target}: Bounded "
                    "monitoring authorization failed."
                )

                print(f"Reason: {exc}")

                print(
                    "AAVSO synchronization blocked. "
                    "Existing cache preserved."
                )

                return cached_df

        if recovery_decision["coverage_incomplete"]:

            print(
                f"WARNING: {target}: Routine AAVSO "
                "coverage may be incomplete."
            )

            print(
                f"Reason: {recovery_decision['reason']}"
            )

            # Missing synchronization history is
            # uncertainty, not proof of a gap.
            #
            # Only a confirmed interruption beyond
            # the 30-day limit creates a persistent
            # coverage-gap warning.
            if (
                recovery_decision["reason"]
                == "Recovery exceeds 30-day limit"
            ):

                try:
                    recorded = (
                        record_routine_coverage_gap(
                            target,
                            recovery_decision,
                        )
                    )

                    if recorded:
                        print(
                            f"{target}: Historical coverage "
                            "gap recorded."
                        )

                    else:
                        # False can mean the gap already
                        # exists or the decision is stale.
                        # Do not assume which occurred.
                        from aavso_refresh_status import (
                            read_status,
                        )

                        current = read_status(
                            ROUTINE_STATUS_FILE
                        ).get(target)

                        if (
                            current is None
                            or not current.get(
                                "coverage_incomplete",
                                False
                            )
                        ):
                            raise RuntimeError(
                                "Coverage gap was not recorded."
                            )

                except Exception as exc:

                    aavso_failed_targets.add(target)

                    print(
                        f"WARNING: {target}: Cannot "
                        "preserve recovery coverage gap."
                    )

                    print(f"Reason: {exc}")

                    print(
                        "Routine synchronization blocked. "
                        "Existing cache preserved."
                    )

                    return cached_df

    print(
        f"{target}: checking for updates"
    )

    print(
        f"AAVSO refresh lookback: "
        f"{lookback_days} days"
    )

    if verify_for_atlas:
        refresh_tracker = tracked_aavso_refresh
    else:
        refresh_tracker = tracked_routine_aavso_refresh

    with refresh_tracker(
        target,
        lookback_days
    ) as mark_success:

        try:
            new_df = get_aavso_data(
                target,
                days=lookback_days
            )

        except requests.RequestException as exc:
            aavso_failed_targets.add(target)

            print(
                f"WARNING: AAVSO update failed for {target}"
            )

            print(f"Reason: {exc}")

            print(
                f"{target}: using existing cached observations"
            )

            return cached_df

        # A successful API response with no new
        # observations is still a valid refresh.
        #
        # Reread the latest cache under its lock
        # so concurrent updates are not lost
        # from the returned DataFrame.
        if len(new_df) == 0:

            try:

                cache_df = merge_aavso_cache(
                    cache_file,
                    new_df,
                    valid_aavso_observation_ids,
                )

            except (
                OSError,
                ValueError,
                pd.errors.ParserError,
            ) as exc:

                aavso_failed_targets.add(target)

                print(
                    f"WARNING: AAVSO cache read "
                    f"failed for {target}."
                )

                print(f"Reason: {exc}")

                return cached_df

            mark_success()

            return cache_df

        # Validate downloaded observations before
        # attempting a cache transaction.
        if not valid_aavso_observation_ids(new_df):

            aavso_failed_targets.add(target)

            print(
                f"WARNING: Invalid AAVSO observation "
                f"IDs for {target}."
            )

            print(
                "Existing cached observations preserved."
            )

            return cached_df

        # The helper acquires a per-cache lock,
        # rereads the latest cache, validates IDs,
        # merges observations, and atomically writes.
        #
        # This prevents stale cache snapshots from
        # overwriting observations saved by another
        # cooperating dashboard process.
        try:

            combined_df = merge_aavso_cache(
                cache_file,
                new_df,
                valid_aavso_observation_ids,
            )

        except (
            OSError,
            ValueError,
            pd.errors.ParserError,
        ) as exc:

            aavso_failed_targets.add(target)

            print(
                f"WARNING: AAVSO cache update failed "
                f"for {target}."
            )

            print(f"Reason: {exc}")

            print(
                "Existing cached observations preserved."
            )

            return cached_df

        # Confirm success only after the protected
        # cache transaction has completed.
        mark_success()

        return combined_df


def make_lightcurve(df, target):

    if len(df) == 0:
        print(f"No data found for {target}")
        return

    df = df.copy()

    df["magnitude"] = pd.to_numeric(
        df["magnitude"],
        errors="coerce"
    )

    df["date"] = Time(
        df["jd_dbl"],
        format="jd"
    ).datetime

    # Display ATLAS coverage for every monitored target.
    use_atlas = True

    if use_atlas:
        fig, (ax, ax_atlas) = plt.subplots(
            2, 1,
            figsize=(10, 6),
            sharex=True,
            gridspec_kw={"height_ratios": [4, 1]}
        )
    else:
        fig, ax = plt.subplots(figsize=(10, 5))
        ax_atlas = None

    # Separate AAVSO detections from upper limits.
    upper_limits = (
        df["fainterthan"]
        .astype(str)
        .str.strip()
        .str.lower()
        .isin(["true", "1", "yes"])
    )

    detections = df[
        ~upper_limits
    ]

    limits = df[
        upper_limits
    ]

    # Actual AAVSO detections
    if not detections.empty:
        ax.scatter(
            detections["date"],
            detections["magnitude"],
            s=12,
            alpha=0.7,
            color="tab:blue",
            label="AAVSO detections"
        )

    # AAVSO upper limits
    ax.scatter(
        limits["date"],
        limits["magnitude"],
        s=28,
        marker="v",
        facecolors="none",
        edgecolors="tab:red",
        linewidths=1.0,
        label="AAVSO upper limits"
    )

    ax.legend(loc="best", fontsize=8)

    ax.invert_yaxis()

    ax.set_title(f"{target} - Last 100 Days")
    ax.set_ylabel("Magnitude")
    ax.grid(alpha=0.3)

    if use_atlas:

        from datetime import datetime, timezone
        import math

        from atlas_test import get_latest_cached_photometry
        from atlas_analyze import load_atlas_photometry

        cached_file = get_latest_cached_photometry(
            target_name=target
        )

        if cached_file is not None:

            observations = load_atlas_photometry(cached_file)

            now_mjd = (
                datetime.now(timezone.utc).timestamp()
                / 86400.0 + 40587.0
            )

            cutoff = now_mjd - 100

            colors = {
                "c": "cyan",
                "o": "darkorange",
            }

            markers = {
                "c": "s",
                "o": "o",
            }

            positions = {
                "c": 1,
                "o": 0,
            }

            for filter_name in ("c", "o"):

                filter_obs = [
                    obs for obs in observations
                    if (
                        obs["filter"] == filter_name
                        and cutoff <= obs["mjd"] <= now_mjd
                        and obs["err"] == 0
                        and math.isfinite(obs["chi_n"])
                        and 0 <= obs["chi_n"] <= 3
                        and math.isfinite(obs["mag5sig"])
                        and obs["mag5sig"] > 0
                        and math.isfinite(obs["flux"])
                        and math.isfinite(obs["flux_error"])
                        and obs["flux_error"] > 0
                    )
                ]

                for obs in filter_obs:

                    date = Time(
                        obs["mjd"],
                        format="mjd"
                    ).datetime

                    deep = obs["mag5sig"] >= 19.0

                    ax_atlas.scatter(
                        date,
                        positions[filter_name],
                        marker=markers[filter_name],
                        s=24,
                        facecolors=(
                            colors[filter_name]
                            if deep else "none"
                        ),
                        edgecolors=colors[filter_name],
                        linewidths=0.8,
                        alpha=0.8
                    )

        else:
            ax_atlas.text(
                0.5,
                0.5,
                "No cached ATLAS photometry available",
                transform=ax_atlas.transAxes,
                ha="center",
                va="center",
                fontsize=9,
                color="gray"
            )

        ax_atlas.set_yticks([0, 1])
        ax_atlas.set_yticklabels(["ATLAS o", "ATLAS c"])

        ax_atlas.set_ylim(-0.6, 1.6)
        ax_atlas.set_ylabel("Coverage")
        ax_atlas.set_xlabel("Date")
        ax_atlas.grid(alpha=0.3)

        ax_atlas.text(
            0.01,
            0.98,
            "Filled: 5σ limit ≥ 19 | Open: shallower",
            transform=ax_atlas.transAxes,
            fontsize=8,
            va="top"
        )

    else:
        ax.set_xlabel("Date")

    plt.tight_layout()

    filename = target.replace(" ", "_")

    plt.savefig(
        f"dashboard/plots/{filename}.png",
        dpi=150
    )

    plt.close(fig)

    print(f"Saved plots/{filename}.png")


### Main program ###

def main():

    global aavso_rate_limit_blocked

    # Reset run-specific AAVSO state.
    # Persistent freshness records are unchanged.
    aavso_rate_limit_blocked = False
    aavso_failed_targets.clear()

    weather_data = {}

    for _, site in observatories.iterrows():

        cloud_cover = get_weather_forecast(
            site["latitude"],
            site["longitude"]
        )

        weather_data[
            site["name"]
        ] = cloud_cover

        print(
            f"{site['name']}: "
            f"{cloud_cover}% clouds"
        )

    os.makedirs("plots", exist_ok=True)

    all_data = {}

    for target in targets:

        print(f"Downloading {target}")

        filename = (
            target
            .replace(" ", "_")
        )

        cache_file = (
            f"cache/{filename}.csv"
        )

        df = update_cached_data(
            target,
            cache_file,
            bounded_monitoring=(target == "MM Hya"),
        )

        all_data[target] = df

        make_lightcurve(df, target)

        create_target_page(
            target
        )


    # Targets with failed AAVSO requests and no cached data.
    aavso_unavailable_targets = {
        target
        for target in targets
        if (
            target in aavso_failed_targets
            and all_data[target].empty
        )
    }

    target_states = {}
    needs_observations = []

    visibility_data = {}

    for target in targets:

        target_row = targets_df[
            targets_df["name"] == target
        ].iloc[0]

        best_site = None
        best_metrics = None
        best_hours = -1

        site_rankings = []

        for _, site in observatories.iterrows():

            metrics = get_visibility_metrics(
                target_row["ra"],
                target_row["dec"],
                site["latitude"],
                site["longitude"],
                site["elevation_m"]
            )

            cloud_cover = weather_data[
                site["name"]
            ]

            weather_adjusted_score = (
                metrics["observable_hours"]
                + metrics["max_altitude"] / 20
                - cloud_cover / 20
            )

            site_rankings.append(
                {
                    "site": site["name"],
                    "hours": metrics["observable_hours"],
                    "altitude": metrics["max_altitude"],
                    "best_time": metrics["best_time"],
                    "cloud_cover": cloud_cover,
                    "quality": cloud_quality(
                        cloud_cover
                    ),
                    "score": weather_adjusted_score
                }
            )

            if (
                metrics["observable_hours"]
                > best_hours
            ):

                best_hours = (
                    metrics["observable_hours"]
                )

                best_site = (
                    site["name"]
                )

                best_metrics = metrics


        site_rankings.sort(
            key=lambda x: x["score"],
            reverse=True
        )

        visibility_data[target] = {
            "site": best_site,
            "hours": best_metrics["observable_hours"],
            "altitude": best_metrics["max_altitude"],
            "best_time": best_metrics["best_time"],
            "rankings": site_rankings
        }

    for target in targets:

        df = all_data[target]

        target_row = targets_df[
            targets_df["name"] == target
        ].iloc[0]

        tier = target_row["tier"]

        observable_hours = (
            visibility_data[target]["hours"]
        )

        state = evaluate_target(
            df=df,
            tier=tier,
            observable_hours=observable_hours
        )

        target_states[target] = state

        if target in aavso_unavailable_targets:

            print(
                f"{target}: AAVSO data unavailable; "
                "excluding from observation-needs ranking"
            )

        elif state.no_recent_data:

            needs_observations.append(
                (
                    target,
                    float("inf")
                )
            )

        elif state.needs_observation:

            needs_observations.append(
                (
                    target,
                    state.days_since_observation
                )
            )

    sorted_targets = sorted(
        targets,
        key=lambda t: (
            t in aavso_unavailable_targets,
            -target_states[t].priority_score
        )
    )

    needs_observations.sort(
        key=lambda x: x[1],
        reverse=True
    )

    sorted_tonight_targets = sorted(
        targets,
        key=lambda t: (
            t in aavso_unavailable_targets,
            -target_states[t].tonight_priority
        )
    )

    update_time = datetime.now().strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    html = """
    <!DOCTYPE html>
    <html>
    <head>
    <title>Period Bouncer Monitor</title>

    <style>

    body {
        font-family: Arial, sans-serif;
        margin: 20px;
        background-color: #f5f5f5;
    }

    .summary-grid {
        display: grid;
        grid-template-columns: 1fr 1fr;
        gap: 30px;
        margin-bottom: 30px;
    }

    .summary-box {
        background: white;
        padding: 15px;
        border-radius: 10px;
        box-shadow: 0px 2px 5px rgba(0,0,0,0.2);
    }

    .grid {
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(500px, 1fr));
        gap: 20px;
    }

    .card {
        background: white;
        padding: 10px;
        border-radius: 10px;
        box-shadow: 0px 2px 5px rgba(0,0,0,0.2);
    }

    .card img {
        width: 100%;
    }

    </style>

    </head>

    <body>

    <h1>Period Bouncer Monitor</h1>

    <p>
    Last Updated: """ + update_time + """
    </p>
    """
    html += """
    <div class="summary-grid">

    <div class="summary-box">

    <h2>Tonight's Highest Priority Targets</h2>

    <ul>
    """

    observable_tonight_targets = [
        t for t in sorted_tonight_targets
        if (
            target_states[t].tonight_priority > 0
            and t not in aavso_unavailable_targets
        )
    ]

    for target in observable_tonight_targets[:5]:

        top_sites = (
            visibility_data[target]
            ["rankings"][:3]
        )

        best_hours = top_sites[0]["hours"]

        if best_hours < 1:

            html += f"""
            <li>
            <b>{target}</b><br>
            Priority: {target_states[target].tonight_priority:.1f}<br>
            Visibility: Not Observable Tonight
            </li>
            """

            continue

        recommendations = ""

        for site_info in top_sites:

            recommendations += (
                f"{site_info['site']} "
                f"({site_info['hours']:.1f} hr, "
                f"{site_info['quality']}, "
                f"{site_info['cloud_cover']:.1f}% clouds)"
                "<br>"
            )

        html += f"""
        <li>
        <b>{target}</b><br>
        Priority: {target_states[target].tonight_priority:.1f}<br>
        Recommended Observatories:<br>
        {recommendations}
        </li>
        """

    html += """
    </ul>

    </div>

    <div class="summary-box">

    <h2>Needs Observations</h2>

    <ul>
    """

    if len(needs_observations) == 0:

        html += """
        <p>No targets currently require additional observations.</p>
        """

    else:

        for target, info in needs_observations:

            top_sites = (
                visibility_data[target]
                ["rankings"][:3]
            )

            best_hours = top_sites[0]["hours"]

            if best_hours < 1:

                if info == float("inf"):

                    html += f"""
                    <li>
                    <b>{target}</b><br>
                    No observations in last 100 days<br>
                    Visibility: Not Observable Tonight
                    </li>
                    """

                else:

                    html += f"""
                    <li>
                    <b>{target}</b><br>
                    {info} days since last observation<br>
                    Visibility: Not Observable Tonight
                    </li>
                    """

                continue

            recommendations = ""

            for site_info in top_sites:

                recommendations += (
                    f"{site_info['site']} "
                    f"({site_info['hours']:.1f} hr, "
                    f"{site_info['quality']}, "
                    f"{site_info['cloud_cover']:.1f}% clouds)"
                    "<br>"
                )

            if info == float("inf"):

                html += f"""
                <li>
                <b>{target}</b><br>
                No observations in last 100 days<br>
                Recommended Observatories:<br>
                {recommendations}
                </li>
                """

            else:

                html += f"""
                <li>
                <b>{target}</b><br>
                {info} days since last observation<br>
                Recommended Observatories:<br>
                {recommendations}
                </li>
                """

    html += """
    </ul>

    </div>

    </div>
    """
    html += """
    <div class="grid">
    """

    for target in sorted_targets:

        filename = target.replace(" ", "_")

        filepath = f"dashboard/plots/{filename}.png"

        score = (
            target_states[target]
            .outburst_score
        )

        priority = (
            target_states[target]
            .priority_score
        )

        age_days = (
            target_states[target]
            .days_since_observation
        )

        site = visibility_data[target]["site"]
        hours = visibility_data[target]["hours"]
        altitude = visibility_data[target]["altitude"]
        best_time = visibility_data[target]["best_time"]
        observable_tonight = hours >= 1
        top_sites = (
            visibility_data[target]
            ["rankings"][:3]
        )

        recommendations_html = ""

        for rank, site_info in enumerate(
            top_sites,
            start=1
        ):

            recommendations_html += f"""
            {rank}. {site_info['site']}<br>
            &nbsp;&nbsp;&nbsp;
            {site_info['hours']:.1f} hr,
            {site_info['quality']}
            {site_info['cloud_cover']:.1f}% clouds
            <br>
            """

        if not observable_tonight:

            visibility_html = (
                "<b>Visibility:</b> "
                "Not Observable Tonight"
            )

        else:

            visibility_html = f"""
            <b>Recommended Observatories:</b><br>
            {recommendations_html}
            <b>Max Altitude:</b> {altitude:.1f}<br>
            <b>Best Time:</b> {best_time}
            """

        if target in aavso_unavailable_targets:

            stats_html = f"""
            <div style="margin-bottom:15px; line-height:1.6;">
            <b>Priority Score:</b> N/A<br>
            <b>Status:</b> AAVSO data unavailable.<br>
            <b>Observation coverage:</b> Unknown.<br>

            {visibility_html}

            </div>
            """

        elif score is None:

            stats_html = f"""
            <div style="margin-bottom:15px; line-height:1.6;">
            <b>Priority Score:</b> {priority:.1f}<br>
            <b>Status:</b> No AAVSO observations during the last 100 days.<br>

            {visibility_html}

            </div>
            """

        else:

            stats_html = f"""
            <div style="margin-bottom:15px; line-height:1.6;">
            <b>Priority Score:</b> {priority:.1f}<br>
            <b>Outburst Score:</b> {score:.2f}<br>
            <b>Days Since Observation:</b> {age_days}<br>

            {visibility_html}

            </div>
            """

        if (
            target in aavso_failed_targets
            and target not in aavso_unavailable_targets
        ):
            stats_html += """
            <p style="color:#b45309;">
            AAVSO update failed. Priority uses cached observations;
            recent coverage has not been verified.
            </p>
            """

        if os.path.exists(filepath):

            plot_version = os.stat(filepath).st_mtime_ns

            img_html = f'''
            <img src="plots/{filename}.png?v={plot_version}"
            alt="{target} Lightcurve">
            '''

        else:

            img_html = '''
            <p>No plot available.</p>
            '''

        html += f"""
        <div class="card">
            <h2>
            <a href="targets/{filename}.html">
            {target}
            </a>
            </h2>

            {stats_html}

            {img_html}

        </div>
        """

    html += """
    </div>
    </body>
    </html>
    """

    with open(
        "dashboard/dashboard.html",
        "w",
        encoding="utf-8"
    ) as f:

        f.write(html)

    print("Dashboard created.")

    email_body = ""

    email_body += (
        "Period Bouncer Monitor\n\n"
    )

    email_body += (
        "Tonight's Highest Priority Targets\n"
    )

    email_body += (
        "----------------------------\n"
    )

    for target in observable_tonight_targets[:5]:

        score = (
            target_states[target].tonight_priority
        )

        top_sites = (
            visibility_data[target]
            ["rankings"][:3]
        )

        best_hours = top_sites[0]["hours"]

        if best_hours < 1:

            email_body += (
                f"{target}\n"
                f"  Priority: {score:.1f}\n"
                "  Visibility: Not Observable Tonight\n\n"
            )

            continue

        email_body += (
            f"{target}\n"
            f"  Priority: {score:.1f}\n"
            f"  Recommended Observatories:\n"
        )

        for site_info in top_sites:

            email_body += (
                f"    - "
                f"{site_info['site']} "
                f"({site_info['hours']:.1f} hr, "
                f"{site_info['quality']}, "
                f"{site_info['cloud_cover']:.1f}% clouds)\n"
            )

        email_body += "\n"

    email_body += (
        "\nNeeds Observations\n"
    )

    email_body += (
        "------------------\n"
    )

    for target, info in needs_observations:

        top_sites = (
            visibility_data[target]
            ["rankings"][:3]
        )

        best_hours = top_sites[0]["hours"]

        if best_hours < 1:

            if info == float("inf"):

                email_body += (
                    f"\n{target}\n"
                    "No observations in last 100 days\n"
                    "Visibility: Not Observable Tonight\n\n"
                )

            else:

                email_body += (
                    f"\n{target}\n"
                    f"{info} days since last observation\n"
                    "Visibility: Not Observable Tonight\n\n"
                )

            continue

        if info == float("inf"):

            email_body += (
                f"\n{target}\n"
                "No observations in last 100 days\n"
                "Recommended Observatories:\n"
            )

        else:

            email_body += (
                f"\n{target}\n"
                f"{info} days since last observation\n"
                "Recommended Observatories:\n"
            )

        for site_info in top_sites:

            email_body += (
                f"  - "
                f"{site_info['site']} "
                f"({site_info['hours']:.1f} hr, "
                f"{site_info['quality']}, "
                f"{site_info['cloud_cover']:.1f}% clouds)\n"
            )

        email_body += "\n"

    try:

        # Report AAVSO data availability in the email summary.
        if aavso_failed_targets:

            email_body += (
                "\nAAVSO Data Availability Warnings\n"
                "--------------------------------\n"
            )

            for target in sorted(aavso_failed_targets):

                if target in aavso_unavailable_targets:

                    email_body += (
                        f"{target}: DATA UNAVAILABLE\n"
                        "AAVSO request failed and no cached "
                        "observations are available.\n"
                        "Observing priority could not be verified.\n\n"
                    )

                else:

                    email_body += (
                        f"{target}: USING CACHED DATA\n"
                        "AAVSO request failed. Priority was "
                        "calculated using previously cached observations.\n"
                        "Recent coverage has not been verified.\n\n"
                    )

        if getattr(config, "SEND_EMAIL", True):
            send_summary_email(
                subject="Period Bouncer Monitor - Daily Summary",
                body=email_body
            )

        else:
            print("Development mode: Email disabled.")


    except Exception as e:

        print(
            f"Email failed: {e}"
        )

    print("Finished")


if __name__ == "__main__":
    main()
