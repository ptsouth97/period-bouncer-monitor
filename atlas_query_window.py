from datetime import datetime, timezone

# LL And coordinates
TARGET_NAME = "LL And"
RA = 10.464554
DEC = 26.622512

# Monitoring interval
LOOKBACK_DAYS = 100

# Current UTC time
now = datetime.now(timezone.utc)

# Convert Unix time to Modified Julian Date
current_mjd = now.timestamp() / 86400.0 + 40587.0

mjd_min = current_mjd - LOOKBACK_DAYS
mjd_max = current_mjd

print(f"Target: {TARGET_NAME}")
print(f"RA: {RA}")
print(f"Dec: {DEC}")
print(f"Current MJD: {current_mjd:.3f}")
print(f"Start MJD: {mjd_min:.3f}")
print(f"End MJD: {mjd_max:.3f}")
print(f"Lookback: {LOOKBACK_DAYS} days")
