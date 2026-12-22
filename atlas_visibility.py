"""Geometric seasonal visibility screening for ATLAS forced-photometry requests.

This is an eligibility heuristic, not an ATLAS observing schedule. A site
qualifies when a target is at least 30 degrees above the horizon for at least
one hour while the Sun is at or below -18 degrees, during the next 24 hours.

ATLAS site coordinates: NASA PDS telescope registry. This module does not
contact the ATLAS API or submit jobs.
"""

from astropy import units as u
from astropy.coordinates import AltAz, EarthLocation, get_sun
from astropy.time import Time
from astropy.utils import iers
import numpy as np

# Prevent IERS auto-download during routine scheduler checks.
iers.conf.auto_download = False

MIN_TARGET_ALT_DEG = 30.0
MAX_SUN_ALT_DEG = -18.0
MIN_DARK_HOURS = 1.0
STEP_MINUTES = 10

# Latitude and longitude in degrees. Elevations are omitted because
# they have negligible impact on this geometric screening calculation.
ATLAS_SITES = {
    "Haleakala": (20.7076, -156.2570),
    "Mauna Loa": (19.5361, -155.5761),
    "Sutherland": (-32.3783, 20.8105),
    "El Sauce": (-30.47103, -70.76498),
}


def atlas_dark_visibility_hours(target_coords, at_time=None):
    """Return approximate qualifying hours per ATLAS site in the next 24 h.

    Parameters
    ----------
    target_coords : astropy.coordinates.SkyCoord
        ICRS target coordinates.
    at_time : astropy.time.Time or None
        UTC starting time. None uses current UTC time.

    Returns
    -------
    dict[str, float]
        Hours with Sun <= -18 deg and target >= 30 deg, by site.

    Raises on calculation errors, allowing the caller to fail closed.
    """
    if STEP_MINUTES <= 0 or 1440 % STEP_MINUTES:
        raise ValueError("STEP_MINUTES must divide 1440")

    start = Time.now() if at_time is None else Time(at_time)
    offsets = np.arange(0, 1440, STEP_MINUTES) * u.min
    times = start + offsets
    sun = get_sun(times)
    results = {}

    for name, (lat, lon) in ATLAS_SITES.items():
        location = EarthLocation(lat=lat * u.deg, lon=lon * u.deg)
        frame = AltAz(obstime=times, location=location)
        sun_alt = sun.transform_to(frame).alt.deg
        target_alt = target_coords.transform_to(frame).alt.deg
        good = (
            np.isfinite(sun_alt)
            & np.isfinite(target_alt)
            & (sun_alt <= MAX_SUN_ALT_DEG)
            & (target_alt >= MIN_TARGET_ALT_DEG)
        )
        results[name] = float(np.count_nonzero(good) * STEP_MINUTES / 60.0)

    return results


def atlas_seasonally_eligible(target_coords, at_time=None):
    """Return (eligible, hours_by_site) using the one-hour criterion."""
    hours = atlas_dark_visibility_hours(target_coords, at_time=at_time)
    return any(value >= MIN_DARK_HOURS for value in hours.values()), hours
