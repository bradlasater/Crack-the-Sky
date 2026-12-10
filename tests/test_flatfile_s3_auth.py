"""How `flatfile_pull` tells broken S3 keys apart from a refused object.

Exit code 3 means "a human must fix the S3 keys in .env". It must fire when
the keys are really broken, and it must not fire for a 403 on one object
while the keys still work: the vendor answers 403 for a dataset above the
plan tier and for a date before the entitled history window, and treating
those as broken keys made a backfill stop on its first old date.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, NoCredentialsError

from ingest.common.config import Settings
from ingest.common.logging_utils import JsonlLogger
from ingest.jobs import flatfile_pull as fp


def _client_error(code: str, status: int, op: str = "HeadObject") -> ClientError:
    return ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, op
    )


class _S3:
    """head/get raise what they are given; list works unless told otherwise."""

    def __init__(self, head_exc: Exception | None = None,
                 get_exc: Exception | None = None,
                 list_works: bool = True) -> None:
        self.head_exc = head_exc
        self.get_exc = get_exc
        self.list_works = list_works
        self.lists = 0

    def head_object(self, Bucket: str, Key: str):  # noqa: N803 - boto3 kwarg
        if self.head_exc is not None:
            raise self.head_exc
        return {"ContentLength": 1}

    def get_object(self, Bucket: str, Key: str):  # noqa: N803 - boto3 kwarg
        if self.get_exc is not None:
            raise self.get_exc
        return {"Body": io.BytesIO(b"")}

    def list_objects_v2(self, **kw: object):
        self.lists += 1
        if not self.list_works:
            raise _client_error("InvalidAccessKeyId", 403, "ListObjectsV2")
        return {"Contents": []}


def _log() -> JsonlLogger:
    return JsonlLogger(path=None, echo=False)


# ---------------------------------------------------------------------------
# Exit 3 and its message
# ---------------------------------------------------------------------------

def test_creds_fail_exits_3_with_the_fix(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        fp._creds_fail("AccessDenied: nope")
    assert exc.value.code == 3
    err = capsys.readouterr().err
    assert "AccessDenied: nope" in err
    assert "MASSIVE_S3_ACCESS_KEY_ID" in err and ".env" in err


@pytest.mark.parametrize(
    ("key_id", "secret"), [(None, None), ("id", None), (None, "secret"), ("", "")]
)
def test_unset_keys_exit_3_before_any_s3_call(tmp_path: Path, key_id, secret) -> None:
    settings = Settings(massive_api_key="k", data_root=tmp_path,
                        massive_s3_access_key_id=key_id,
                        massive_s3_secret_access_key=secret)
    with pytest.raises(SystemExit) as exc:
        fp._s3_client(settings)
    assert exc.value.code == 3


# ---------------------------------------------------------------------------
# What counts as an auth error
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("code", sorted(fp._AUTH_ERROR_CODES))
def test_every_listed_code_is_an_auth_error(code: str) -> None:
    assert fp._is_auth_error(_client_error(code, 400))


def test_any_403_is_an_auth_error_whatever_the_code() -> None:
    assert fp._is_auth_error(_client_error("SomethingNew", 403))


@pytest.mark.parametrize(("code", "status"),
                         [("404", 404), ("NoSuchKey", 404), ("InternalError", 500),
                          ("SlowDown", 503)])
def test_other_errors_are_not_auth_errors(code: str, status: int) -> None:
    assert not fp._is_auth_error(_client_error(code, status))


def test_credentials_work_when_a_list_succeeds() -> None:
    assert fp._credentials_work(_S3(), "flatfiles") is True


def test_credentials_do_not_work_when_the_list_fails() -> None:
    assert fp._credentials_work(_S3(list_works=False), "flatfiles") is False


# ---------------------------------------------------------------------------
# HEAD: 403 with working keys is "not entitled", not "fix your keys"
# ---------------------------------------------------------------------------

def test_403_with_working_keys_is_not_entitled() -> None:
    s3 = _S3(head_exc=_client_error("AccessDenied", 403))
    miss = fp._head_with_retry(s3, "flatfiles", "k", _log(), wait_for_publish=False)
    assert miss == fp.NOT_ENTITLED
    assert s3.lists == 1


def test_403_with_broken_keys_exits_3() -> None:
    s3 = _S3(head_exc=_client_error("AccessDenied", 403), list_works=False)
    with pytest.raises(SystemExit) as exc:
        fp._head_with_retry(s3, "flatfiles", "k", _log(), wait_for_publish=False)
    assert exc.value.code == 3


def test_no_credentials_on_head_exits_3() -> None:
    s3 = _S3(head_exc=NoCredentialsError())
    with pytest.raises(SystemExit) as exc:
        fp._head_with_retry(s3, "flatfiles", "k", _log(), wait_for_publish=False)
    assert exc.value.code == 3


def test_a_server_error_on_head_is_raised_not_excused() -> None:
    """A 500 is neither a miss nor an auth problem; run_job decides on a retry."""
    s3 = _S3(head_exc=_client_error("InternalError", 500))
    with pytest.raises(ClientError):
        fp._head_with_retry(s3, "flatfiles", "k", _log(), wait_for_publish=False)
    assert s3.lists == 0


def test_an_existing_object_is_no_miss() -> None:
    assert fp._head_with_retry(_S3(), "flatfiles", "k", _log()) is None


# ---------------------------------------------------------------------------
# GET
# ---------------------------------------------------------------------------

def test_auth_error_on_download_exits_3(tmp_path: Path) -> None:
    s3 = _S3(get_exc=_client_error("SignatureDoesNotMatch", 403, "GetObject"))
    with pytest.raises(SystemExit) as exc:
        fp._download(s3, "flatfiles", "k", tmp_path / "x.csv.gz")
    assert exc.value.code == 3


def test_other_errors_on_download_are_raised(tmp_path: Path) -> None:
    s3 = _S3(get_exc=_client_error("InternalError", 500, "GetObject"))
    with pytest.raises(ClientError):
        fp._download(s3, "flatfiles", "k", tmp_path / "x.csv.gz")
