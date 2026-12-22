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

    selected = choose_next_atlas_request(
        jobs=jobs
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
