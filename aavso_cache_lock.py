"""
Concurrency-safe AAVSO photometry cache operations.

Provides:
- Per-cache advisory file locking.
- Atomic CSV replacement.
- Merge against the latest cached observations.
"""

import fcntl
import os
import tempfile

from contextlib import contextmanager
from pathlib import Path

import pandas as pd


@contextmanager
def locked_aavso_cache(cache_file):
    """
    Acquire an exclusive lock for one AAVSO cache.

    All cooperating writers must use the same
    lock-file convention.
    """

    cache_path = Path(cache_file)

    lock_path = Path(
        str(cache_path) + ".lock"
    )

    lock_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    with open(lock_path, "a+") as lock_file:

        fcntl.flock(
            lock_file.fileno(),
            fcntl.LOCK_EX,
        )

        try:
            yield cache_path

        finally:
            fcntl.flock(
                lock_file.fileno(),
                fcntl.LOCK_UN,
            )


def atomic_write_aavso_cache(
    dataframe,
    cache_file,
):
    """
    Atomically replace an AAVSO CSV cache.

    Caller must hold the corresponding cache lock.
    """

    cache_path = Path(cache_file)

    cache_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = None

    try:

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".csv",
            prefix=".aavso_",
            dir=cache_path.parent,
            delete=False,
        ) as temporary_file:

            temporary_path = temporary_file.name

            dataframe.to_csv(
                temporary_file,
                index=False,
            )

            temporary_file.flush()

            os.fsync(
                temporary_file.fileno()
            )

        os.replace(
            temporary_path,
            cache_path,
        )

    finally:

        if (
            temporary_path is not None
            and os.path.exists(temporary_path)
        ):

            os.unlink(temporary_path)


def merge_aavso_cache(
    cache_file,
    new_df,
    validate_ids,
):
    """
    Merge downloaded observations with the latest
    cache under an exclusive lock.

    validate_ids must validate each dataset's
    observation IDs independently.
    """

    if not validate_ids(new_df):
        raise ValueError(
            "Invalid downloaded AAVSO observation IDs."
        )

    with locked_aavso_cache(cache_file) as cache_path:

        if cache_path.exists():

            try:

                cached_df = pd.read_csv(
                    cache_path
                )

            except pd.errors.EmptyDataError:

                # A zero-byte legacy cache contains
                # no recoverable observations.
                #
                # Treat it as empty while retaining
                # the downloaded column schema.
                cached_df = pd.DataFrame(
                    columns=new_df.columns
                )

            if not cached_df.empty:

                if not validate_ids(cached_df):
                    raise ValueError(
                        "Invalid cached AAVSO observation IDs."
                    )

        else:

            cached_df = pd.DataFrame(
                columns=new_df.columns
            )

        if new_df.empty:

            # Initialize a missing cache with a
            # valid empty CSV schema.
            #
            # Never overwrite an existing cache
            # merely because the API returned
            # zero observations.
            if (
                not cache_path.exists()
                or cache_path.stat().st_size == 0
            ):

                # Initialize missing or zero-byte
                # caches with a readable CSV schema.
                #
                # Never overwrite an existing
                # populated cache.
                atomic_write_aavso_cache(
                    cached_df,
                    cache_path,
                )

            return cached_df

        combined_df = pd.concat(
            [
                cached_df,
                new_df,
            ],
            ignore_index=True,
        )

        combined_df = (
            combined_df
            .drop_duplicates(
                subset=["id"],
                keep="last",
            )
            .sort_values(
                "jd_dbl"
            )
        )

        atomic_write_aavso_cache(
            combined_df,
            cache_path,
        )

        return combined_df
