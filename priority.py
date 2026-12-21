from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import pandas as pd

from astropy.time import Time


@dataclass
class TargetState:

    tier: int

    outburst_score: Optional[float]

    priority_score: float

    tonight_priority: float

    days_since_observation: Optional[int]

    needs_observation: bool

    no_recent_data: bool


def observation_threshold(
    tier
):

    return {
        1: 4,
        2: 7,
        3: 14
    }[tier]


def calculate_age_days(
    latest_jd
):

    latest_obs = Time(
        latest_jd,
        format="jd"
    ).to_datetime()

    return (
        datetime.utcnow()
        - latest_obs
    ).days


def calculate_outburst_score(df):
    """
    Calculate an outburst score using actual AAVSO
    magnitude detections, excluding upper limits.
    """

    if df.empty:
        return None

    detections = df.copy()

    # Exclude observations reporting only upper limits.
    if "fainterthan" in detections.columns:

        upper_limits = (
            detections["fainterthan"]
            .astype(str)
            .str.strip()
            .str.lower()
            .isin(["true", "1", "yes"])
        )

        detections = detections.loc[
            ~upper_limits
        ].copy()

    # Ensure chronological ordering.
    detections["jd_dbl"] = pd.to_numeric(
        detections["jd_dbl"],
        errors="coerce"
    )

    detections["magnitude"] = pd.to_numeric(
        detections["magnitude"],
        errors="coerce"
    )

    detections = (
        detections
        .dropna(subset=["jd_dbl", "magnitude"])
        .sort_values("jd_dbl")
    )

    mags = detections["magnitude"]

    if len(mags) < 5:
        return None

    baseline = mags.median()

    recent_mag = mags.tail(5).median()

    return baseline - recent_mag


def calculate_priority_score(
    tier,
    age_days,
    outburst_score
):

    tier_weight = {
        1: 100,
        2: 50,
        3: 0
    }

    return (
        tier_weight[tier]
        + max(
            0,
            outburst_score or 0
        ) * 20
        + min(age_days, 60)
    )


def calculate_tonight_priority(
    priority_score,
    observable_hours
):

    if observable_hours < 1:
        return 0

    return (
        priority_score
        + observable_hours * 5
    )


def evaluate_target(
    df,
    tier,
    observable_hours
):

    if len(df) == 0:

        priority_score = 200

        return TargetState(
            tier=tier,
            outburst_score=None,
            priority_score=priority_score,
            tonight_priority=calculate_tonight_priority(
                priority_score,
                observable_hours
            ),
            days_since_observation=None,
            needs_observation=True,
            no_recent_data=True
        )

    latest_jd = df["jd_dbl"].max()

    age_days = calculate_age_days(
        latest_jd
    )

    outburst_score = (
        calculate_outburst_score(
            df
        )
    )

    if outburst_score is None:
        outburst_score = -999

    priority_score = (
        calculate_priority_score(
            tier,
            age_days,
            outburst_score
        )
    )

    return TargetState(
        tier=tier,
        outburst_score=outburst_score,
        priority_score=priority_score,
        tonight_priority=(
            calculate_tonight_priority(
                priority_score,
                observable_hours
            )
        ),
        days_since_observation=age_days,
        needs_observation=(
            age_days >=
            observation_threshold(
                tier
            )
        ),
        no_recent_data=False
    )
