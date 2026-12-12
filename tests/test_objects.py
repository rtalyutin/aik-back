"""Exercise the production S3 adapter using a botocore stub, without a live bucket."""

import io

import pytest
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from botocore.stub import Stubber
from conftest import settings

from bis.common import Problem, digest
from bis.media import Objects


def test_conditional_put_verified_replay_and_delete(monkeypatch, tmp_path):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    s = Objects(
        settings(tmp_path, s3_bucket="test-bucket", s3_endpoint="https://s3.example.invalid")
    )
    data = b"sha256 verified test object"
    key = digest(data)
    params = {"Bucket": "test-bucket", "Key": key}
    put = {**params, "Body": data, "IfNoneMatch": "*"}

    def get(content):
        return {"Body": StreamingBody(io.BytesIO(content), len(content))}

    with Stubber(s.s3) as stub:
        stub.add_response("put_object", {}, put)
        stub.add_response("get_object", get(data), params)
        assert s.put(data) == key
        stub.add_client_error(
            "put_object", "PreconditionFailed", http_status_code=412, expected_params=put
        )
        stub.add_response("get_object", get(data), params)
        assert s.put(data) == key
        stub.add_client_error(
            "put_object", "PreconditionFailed", http_status_code=412, expected_params=put
        )
        stub.add_response("get_object", get(b"different"), params)
        with pytest.raises(Problem) as err:
            s.put(data)
        assert err.value.code == "HASH_MISMATCH"
        stub.add_client_error(
            "put_object", "AccessDenied", http_status_code=403, expected_params=put
        )
        with pytest.raises(ClientError):
            s.put(data)
        for code in (403, 200, 404):
            stub.add_response("delete_object", {}, params)
            if code == 200:
                stub.add_response("head_object", {}, params)
                with pytest.raises(Problem) as err:
                    s.delete(key)
                assert err.value.code == "DELETE_NOT_CONFIRMED"
            else:
                stub.add_client_error(
                    "head_object", str(code), http_status_code=code, expected_params=params
                )
                if code == 403:
                    with pytest.raises(ClientError):
                        s.delete(key)
                else:
                    s.delete(key)
        stub.assert_no_pending_responses()
    s.s3.close()
