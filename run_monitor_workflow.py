"""
Integrated Period Bouncer Monitor development workflow.

Execution order:
1. Synchronize completed ATLAS photometry.
2. Refresh AAVSO data and update dashboard.
3. Evaluate ATLAS scheduling candidates.

ATLAS submissions are disabled.
Production is not modified.
"""

import atlas_submit
import update_dashboard
import run_atlas_scheduler


def main():

    print()
    print("PERIOD BOUNCER MONITOR")
    print("INTEGRATED DEVELOPMENT WORKFLOW")
    print("=" * 60)

    if not atlas_submit.DRY_RUN:
        raise RuntimeError(
            "ATLAS DRY_RUN must remain enabled."
        )

    print()
    print("STEP 1: ATLAS PHOTOMETRY SYNCHRONIZATION")
    print("=" * 60)

    atlas_status = atlas_submit.main()

    if atlas_status not in (
        "success",
        "degraded",
        "partial"
    ):
        raise RuntimeError(
            "ATLAS synchronization returned "
            "an invalid status."
        )

    if atlas_status == "degraded":
        print(
            "WARNING: ATLAS synchronization degraded. "
            "Using available cached photometry."
        )

    elif atlas_status == "partial":
        print(
            "WARNING: Some ATLAS targets "
            "could not be synchronized."
        )

    print()
    print("STEP 2: AAVSO REFRESH AND DASHBOARD UPDATE")
    print("=" * 60)

    update_dashboard.main()

    aavso_failed_targets = set(
        update_dashboard.aavso_failed_targets
    )

    if aavso_failed_targets:
        print()
        print(
            "WARNING: AAVSO refresh failed for "
            f"{len(aavso_failed_targets)} targets."
        )

        for target in sorted(aavso_failed_targets):
            print(f"  - {target}")

    print()
    print("STEP 3: ATLAS SCHEDULER EVALUATION")
    print("=" * 60)

    scheduler_success = run_atlas_scheduler.main()

    if scheduler_success is not True:
        raise RuntimeError(
            "ATLAS scheduler evaluation failed. "
            "Integrated workflow incomplete."
        )

    print()
    print("INTEGRATED WORKFLOW SUMMARY")
    print("=" * 60)

    print(f"ATLAS synchronization: {atlas_status}")
    print("Dashboard update: completed")
    print("ATLAS scheduler: completed")

    print(
        f"AAVSO refresh failures: "
        f"{len(aavso_failed_targets)}"
    )

    if (
        atlas_status == "success"
        and not aavso_failed_targets
    ):
        print("Overall status: SUCCESS")
    else:
        print("Overall status: DEGRADED")

        if atlas_status != "success":
            print(
                "WARNING: Some ATLAS synchronization "
                "operations were unsuccessful."
            )

        if aavso_failed_targets:
            print(
                "WARNING: Some AAVSO refreshes failed. "
                "Existing cached observations were "
                "preserved where available."
            )

    print("No ATLAS submissions requested.")

if __name__ == "__main__":
    main()
