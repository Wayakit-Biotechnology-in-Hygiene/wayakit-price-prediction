"""Unit tests of `pi_archive.py` (archive of each run's scraping results in S3, Mafer 2026-12-06).

A fake boto3 session (`FakeSession`) answers `sts.get_caller_identity` with a fake account and
records `s3.upload_file`; nothing reaches AWS. What it proves:

- keys are `data/runs/<run id>/<file name>` in the bucket `config.bucket_name(<account>)`;
- the run id comes from `PI_RUN_ID` (validated) or, when unset or empty, the current UTC time;
- every file is checked (exists, not empty, distinct names) before the first upload: a bad
  argument uploads nothing;
- any failure exits 1; an AWS error is logged with its class and error code only, never its
  message, the bucket name or the account ID.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import pytest

from infra import config
from tests.conftest import load_module

# load_module gives it the test log_config (no log file outside the repo, no propagation).
pi_archive = load_module("pi_archive.py")

pytestmark = pytest.mark.unit

ACCOUNT = "123456789012"
RUN_ID = "2026-12-31T035000Z"


class FakeClientError(Exception):
    """Shaped like botocore's ClientError: a `response` with an error code and a message."""

    def __init__(self, code, message):
        super().__init__(message)
        self.response = {"Error": {"Code": code, "Message": message}}


class FakeS3:
    def __init__(self, fail_on=None, error=None):
        self.uploads = []
        self.fail_on = fail_on
        self.error = error

    def upload_file(self, path, bucket, key):
        if self.fail_on is not None and len(self.uploads) == self.fail_on:
            raise self.error
        self.uploads.append((path, bucket, key))


class FakeSts:
    def get_caller_identity(self):
        return {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/x/y"}


class FakeSession:
    def __init__(self, s3=None):
        self.s3 = s3 or FakeS3()
        self.clients = []

    def client(self, name, **kwargs):
        self.clients.append(name)
        return {"s3": self.s3, "sts": FakeSts()}[name]


@pytest.fixture
def files(tmp_path):
    competitors = tmp_path / "competitors_complete.csv"
    competitors.write_text("date,product\n2026-12-31,x\n", encoding="utf-8")
    coverage = tmp_path / "coverage_report.csv"
    coverage.write_text("site,found\namazon,3\n", encoding="utf-8")
    return [str(competitors), str(coverage)]


@pytest.fixture
def logs(caplog):
    """Captures `pi_archive.logger` (the test log_config does not propagate to the root logger)."""
    logger = pi_archive.logger
    caplog.set_level(logging.DEBUG, logger=logger.name)
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


@pytest.fixture
def run_id(monkeypatch):
    monkeypatch.setenv(pi_archive.RUN_ID_ENV, RUN_ID)
    return RUN_ID


def test_uploads_each_file_under_the_run_folder(files, run_id):
    session = FakeSession()
    assert pi_archive.main(files, session=session) == 0
    bucket = config.bucket_name(ACCOUNT)
    assert session.s3.uploads == [
        (files[0], bucket, f"data/runs/{RUN_ID}/competitors_complete.csv"),
        (files[1], bucket, f"data/runs/{RUN_ID}/coverage_report.csv"),
    ]


def test_keys_stay_under_the_data_prefix_the_instance_role_may_write():
    key = pi_archive.archive_key(RUN_ID, "/any/where/competitors_complete.csv")
    assert key.startswith(config.DATA_PREFIX)
    assert key == f"{config.DATA_PREFIX}runs/{RUN_ID}/competitors_complete.csv"


def test_without_pi_run_id_the_current_utc_time_is_used():
    now = datetime(2026, 12, 31, 3, 50, 0, tzinfo=timezone.utc)
    assert pi_archive.run_id_from_env({}, now=now) == RUN_ID
    assert pi_archive.run_id_from_env({pi_archive.RUN_ID_ENV: "  "}, now=now) == RUN_ID


@pytest.mark.parametrize("bad", ["2026-12-31", "2026-12-31T03:50:00Z", "../../state", "x" * 18])
def test_a_malformed_run_id_uploads_nothing(files, monkeypatch, bad):
    monkeypatch.setenv(pi_archive.RUN_ID_ENV, bad)
    session = FakeSession()
    assert pi_archive.main(files, session=session) == 1
    assert session.s3.uploads == []


def test_a_missing_file_uploads_nothing(files, run_id, tmp_path):
    session = FakeSession()
    assert pi_archive.main([files[0], str(tmp_path / "nope.csv")], session=session) == 1
    assert session.s3.uploads == []
    assert session.clients == []  # checked before touching AWS


def test_an_empty_file_uploads_nothing(files, run_id, tmp_path):
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    session = FakeSession()
    assert pi_archive.main([files[0], str(empty)], session=session) == 1
    assert session.s3.uploads == []


def test_two_files_with_the_same_name_upload_nothing(files, run_id, tmp_path):
    other = tmp_path / "sub"
    other.mkdir()
    twin = other / "competitors_complete.csv"
    twin.write_text("a\n1\n", encoding="utf-8")
    session = FakeSession()
    assert pi_archive.main([files[0], str(twin)], session=session) == 1
    assert session.s3.uploads == []


def test_no_arguments_is_an_error():
    with pytest.raises(SystemExit) as exc:
        pi_archive.main([], session=FakeSession())
    assert exc.value.code != 0


def test_an_aws_error_exits_1_and_logs_no_message_bucket_or_account(files, run_id, logs):
    secret_message = f"Access Denied for arn:aws:iam::{ACCOUNT}:role/x on price-intelligence-{ACCOUNT}"
    s3 = FakeS3(fail_on=1, error=FakeClientError("AccessDenied", secret_message))
    assert pi_archive.main(files, session=FakeSession(s3)) == 1
    text = logs.text
    assert "FakeClientError" in text and "AccessDenied" in text
    assert ACCOUNT not in text
    assert "Access Denied" not in text
    assert config.bucket_name(ACCOUNT) not in text


def test_success_logs_keys_but_never_the_bucket_or_account(files, run_id, logs):
    assert pi_archive.main(files, session=FakeSession()) == 0
    assert f"data/runs/{RUN_ID}/competitors_complete.csv" in logs.text
    assert ACCOUNT not in logs.text


def test_importing_needs_no_aws():
    """boto3 is imported inside main() only when no session is given."""
    source = open(pi_archive.__file__, encoding="utf-8").read()
    head = source.split("def main(")[0]
    assert "import boto3" not in head
