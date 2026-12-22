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

    atlas_submit.main()

    print()
    print("STEP 2: AAVSO REFRESH AND DASHBOARD UPDATE")
    print("=" * 60)

    update_dashboard.main()

    print()
    print("STEP 3: ATLAS SCHEDULER EVALUATION")
    print("=" * 60)

    run_atlas_scheduler.main()

    print()
    print("INTEGRATED WORKFLOW COMPLETE")
    print("=" * 60)
    print("No ATLAS submissions requested.")


if __name__ == "__main__":
    main()
