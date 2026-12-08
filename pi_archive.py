"""Archives a pipeline run's data files in the Price Intelligence S3 bucket.

Each monthly run used to overwrite `scraper/competitors_complete.csv` and the prediction report, so
no history of competitor prices or of our own suggestions was kept. `run_pipeline.sh` now calls this
script after the scraping and after the predictions (Mafer, 2026-12-06): the files go to

    s3://price-intelligence-<account>/data/runs/<run id>/<file name>

where `<run id>` is the UTC start time of the run (`PI_RUN_ID`, exported by `run_pipeline.sh`, e.g.
`2026-12-31T035000Z`), so both calls of one run share a folder and two runs never overwrite each
other. The bucket and the `data/` prefix already exist (F3, `infra/bucket.py`) and the instance role
already has `s3:PutObject` there (`infra/instance_role.py`); nothing in AWS changes. The bucket's
default encryption applies.

Usage (from the repo root)::

    PI_RUN_ID=2026-12-31T035000Z python pi_archive.py scraper/competitors_complete.csv scraper/coverage_report.csv

Fails loudly (exit 1) when a file is missing or empty, the run id is malformed or the upload
fails. Logs never carry the bucket name or an AWS error message (both can hold the account ID): only
the S3 key, the exception class and the AWS error code.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, timezone

from infra import config
from log_config import get_logger

logger = get_logger()

RUNS_PREFIX = f"{config.DATA_PREFIX}runs/"
RUN_ID_ENV = "PI_RUN_ID"
RUN_ID_FORMAT = "%Y-%m-%dT%H%M%SZ"
_RUN_ID_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{6}Z")


class ArchiveError(Exception):
    """A file cannot be archived (missing, empty, bad run id); never carries AWS details."""


def run_id_from_env(environ=os.environ, now=None) -> str:
    """`PI_RUN_ID` when set and non-empty (must match `YYYY-MM-DDTHHMMSSZ`), else the current UTC time."""
    value = (environ.get(RUN_ID_ENV) or "").strip()
    if not value:
        return (now or datetime.now(timezone.utc)).strftime(RUN_ID_FORMAT)
    if not _RUN_ID_RE.fullmatch(value):
        raise ArchiveError(f"{RUN_ID_ENV} must look like 2026-12-31T035000Z, got {value!r}.")
    return value


def archive_key(run_id: str, path: str) -> str:
    """S3 key of one archived file: data/runs/<run id>/<file name>."""
    if not _RUN_ID_RE.fullmatch(run_id):
        raise ArchiveError(f"Bad run id {run_id!r}.")
    return f"{RUNS_PREFIX}{run_id}/{os.path.basename(path)}"


def archive(paths, run_id: str, session) -> list[str]:
    """Uploads every file in `paths` under the run's folder; returns the keys written.

    All files are checked (exist, not empty, distinct names) before the first upload, so a bad
    argument never leaves half a run archived. `session` is a boto3 Session (tests pass a fake).
    """
    if not paths:
        raise ArchiveError("No files to archive.")
    keys = [archive_key(run_id, p) for p in paths]
    if len(set(keys)) != len(keys):
        raise ArchiveError("Two files have the same name: they would overwrite each other.")
    for path in paths:
        if not os.path.isfile(path):
            raise ArchiveError(f"File not found: {path}")
        if os.path.getsize(path) == 0:
            raise ArchiveError(f"File is empty: {path}")
    account = session.client("sts").get_caller_identity()["Account"]
    bucket = config.bucket_name(account)
    s3 = session.client("s3")
    for path, key in zip(paths, keys):
        s3.upload_file(path, bucket, key)
        logger.info(f"Archived {path} -> {key} ({os.path.getsize(path)} bytes).")
    return keys


def _aws_error_code(exc) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code", "")) or "unknown"
    return "n/a"


def main(argv=None, session=None) -> int:
    parser = argparse.ArgumentParser(description="Archives run files in the PI S3 bucket (data/runs/<run id>/).")
    parser.add_argument("files", nargs="+", help="Files to archive (their names become the S3 key names).")
    args = parser.parse_args(argv)
    try:
        run_id = run_id_from_env()
        if session is None:
            import boto3  # only when really uploading: tests and --help need no AWS
            session = boto3.session.Session(region_name=config.REGION)
        keys = archive(args.files, run_id, session)
    except ArchiveError as exc:
        logger.error(f"Archive failed: {exc}")
        return 1
    except Exception as exc:  # AWS or network: class and error code only, never the message
        logger.error(f"Archive failed: {type(exc).__name__} (AWS error code: {_aws_error_code(exc)}).")
        return 1
    logger.info(f"Run {run_id}: {len(keys)} file(s) archived under {RUNS_PREFIX}{run_id}/.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
