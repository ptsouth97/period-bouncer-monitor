"""
Standalone ATLAS scheduler.

Development version:
- Retrieves the live ATLAS job queue.
- Evaluates candidates using AAVSO priorities.
- Enforces freshness and seasonal eligibility.
- Does not reserve ledger entries.
- Does not submit ATLAS requests.
- Does not modify production.
"""

from atlas_submit import (
    current_mjd,
    LOOKBACK_DAYS,
    choose_next_atlas_request,
    get_existing_jobs,
)



def verify_selected_candidate(target_name):
    """
    Ensure the selected ATLAS candidate has
    verified historical AAVSO coverage.

    Performs targeted retrieval only when
    existing verification is insufficient.

    Does not submit ATLAS requests.
    """

    from pathlib import Path

    from atlas_submit import (
        verify_aavso_submission_freshness,
    )

    from update_dashboard import (
        update_cached_data,
    )

    cache_name = target_name.replace(" ", "_")

    cache_file = (
        Path("cache") / f"{cache_name}.csv"
    )

    if verify_aavso_submission_freshness(
        target_name
    ):
        print(
            f"{target_name}: Existing historical "
            "AAVSO verification is sufficient."
        )
        return True

    print(
        f"{target_name}: Historical AAVSO "
        "verification required."
    )

    try:
        update_cached_data(
            target_name,
            cache_file,
            verify_for_atlas=True,
        )

    except Exception as exc:
        print(
            f"{target_name}: Historical AAVSO "
            f"verification failed: {exc}"
        )
        return False

    # A returned DataFrame does not establish
    # successful verification. Independently
    # check the recorded freshness status.
    if not verify_aavso_submission_freshness(
        target_name
    ):
        print(
            f"{target_name}: Historical AAVSO "
            "coverage remains unverified."
        )
        return False

    print(
        f"{target_name}: Historical AAVSO "
        "coverage verified."
    )

    return True


def main():

    print()
    print("ATLAS STANDALONE SCHEDULER")
    print("=" * 50)

    now = current_mjd()

    mjd_min = now - LOOKBACK_DAYS
    mjd_max = now

    print(f"Current MJD: {now:.3f}")
    print(f"Lookback: {LOOKBACK_DAYS} days")
    print(f"MJD interval: {mjd_min:.3f} - {mjd_max:.3f}")

    print()
    print("MODE: LIVE QUEUE INSPECTION")
    print("HTTP submissions: disabled")

    try:
        jobs = get_existing_jobs()

        if not isinstance(jobs, list):
            raise ValueError("Invalid ATLAS queue response")

    except Exception as exc:
        print(f"ATLAS queue retrieval failed: {exc}")
        print("Scheduling blocked.")
        return False

    print(f"Existing ATLAS jobs: {len(jobs)}")

    preliminary = choose_next_atlas_request(
        jobs=jobs,
        require_verified_aavso=False,
    )

    selected = None

    if preliminary is not None:

        target_name = preliminary["target"]

        print()
        print("TARGETED AAVSO VERIFICATION")
        print("=" * 50)

        if verify_selected_candidate(target_name):

            # Reevaluate using the existing
            # fail-closed eligibility checks.
            verified = choose_next_atlas_request(
                jobs=jobs,
                require_verified_aavso=True,
            )

            # Do not silently substitute another
            # target after verification.
            if (
                verified is not None
                and verified["target"] == target_name
            ):
                selected = verified

            else:
                print(
                    f"{target_name}: No longer eligible "
                    "after verification."
                )

        else:
            print(
                f"{target_name}: Scheduling blocked "
                "because historical AAVSO coverage "
                "could not be verified."
            )

    print()
    print("SCHEDULER RESULT")
    print("=" * 50)

    if selected is None:
        print("No eligible ATLAS candidates.")
    else:
        print(f"Candidate: {selected['target']}")
        print(f"Priority: {selected['priority']}")
        print(f"Action: {selected['action']}")
        print(f"Existing job: {selected['job_id']}")
        print("Candidate requires final submission safeguards.")

    print()
    print("No ATLAS requests submitted.")

    return True


if __name__ == "__main__":
    main()
