from datetime import timedelta

import jwt
import pytest

from app.core.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)


def test_password_hash_roundtrip():
    # passlib/bcrypt 버전이 어긋나면 해시 생성 자체가 실패해 계정 생성이 막힌다 (bcrypt 5.x).
    hashed = hash_password("correct horse battery")
    assert verify_password("correct horse battery", hashed)
    assert not verify_password("wrong password", hashed)


def test_access_token_roundtrip():
    assert decode_access_token(create_access_token("42")) == "42"


def test_expired_access_token_is_rejected():
    token = create_access_token("42", expires_delta=timedelta(seconds=-1))
    with pytest.raises(jwt.PyJWTError):
        decode_access_token(token)


def test_access_token_signed_with_other_key_is_rejected():
    token = jwt.encode({"sub": "42"}, "fake-other-secret-0123456789-abcdef", algorithm="HS256")
    with pytest.raises(jwt.PyJWTError):
        decode_access_token(token)
