"""Profiel van de agent-assertie (NHI4): ES256, aud, looptijd, iat, jti, iss gelijk aan sub."""

from __future__ import annotations

import base64
import json
import math
import secrets
import time
from collections.abc import Callable
from typing import Any

import jwt
import pytest

from lifecycle.assertion import (
    ALG,
    AssertionError,
    KeyPair,
    sub_out_assertion,
    verify_assertion,
    verify_jwk,
)

AUD = "http://gateway.test/mcp"
SUB = "agent-1"
SKEW = 5


@pytest.fixture(scope="module")
def pair() -> KeyPair:
    return KeyPair.new()


def _token(pair: KeyPair, **claims: Any) -> str:
    now = int(time.time())
    base = {
        "iss": SUB,
        "sub": SUB,
        "aud": AUD,
        "iat": now,
        "exp": now + 60,
        "jti": secrets.token_urlsafe(24),
    }
    return jwt.encode({**base, **claims}, pair.private, algorithm=ALG)


def _code(token: str, pair: KeyPair) -> str:
    with pytest.raises(AssertionError) as error:
        verify_assertion(token, pair.public_jwk(), AUD, SKEW)
    return error.value.code


def _b64(part: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()


def test_valid_assertion(pair: KeyPair) -> None:
    token = pair.assertion(SUB, AUD)
    claims = verify_assertion(token, pair.public_jwk(), AUD, SKEW)
    assert (claims["sub"], claims["aud"]) == (SUB, AUD)
    assert sub_out_assertion(token) == SUB


def test_expired(pair: KeyPair) -> None:
    now = int(time.time())
    assert _code(_token(pair, iat=now - 120, exp=now - 60), pair) == "assertion_expired"


def test_exp_far_in_the_future(pair: KeyPair) -> None:
    now = int(time.time())
    assert _code(_token(pair, exp=now + 3600), pair) == "assertion_invalid"
    # Ook de eigen client kapt de looptijd af op 60 s.
    claims = jwt.decode(pair.assertion(SUB, AUD, 3600), options={"verify_signature": False})
    assert claims["exp"] - claims["iat"] == 60


def test_wrong_aud(pair: KeyPair) -> None:
    assert _code(_token(pair, aud="http://registry.test"), pair) == "assertion_invalid"


def test_iat_in_the_future(pair: KeyPair) -> None:
    now = int(time.time())
    assert _code(_token(pair, iat=now + 120, exp=now + 150), pair) == "assertion_invalid"


@pytest.mark.parametrize("length", [8, 200])
def test_jti_length(pair: KeyPair, length: int) -> None:
    assert _code(_token(pair, jti="j" * length), pair) == "assertion_invalid"


def test_iss_differs_of_sub(pair: KeyPair) -> None:
    token = _token(pair, iss="iemand-otherwise")
    assert _code(token, pair) == "assertion_invalid"
    with pytest.raises(AssertionError):
        sub_out_assertion(token)


def test_hs256_denied(pair: KeyPair) -> None:
    # Klassieke algoritmeverwarring: de publieke sleutel als HMAC-geheim.
    now = int(time.time())
    claims = {"iss": SUB, "sub": SUB, "aud": AUD, "iat": now, "exp": now + 60, "jti": "x" * 24}
    head = _b64({"alg": "HS256", "typ": "JWT"})
    content = _b64(claims)
    token = f"{head}.{content}.{_b64({'signature': 'false_value'})}"
    with pytest.raises(AssertionError) as error:
        sub_out_assertion(token)
    assert error.value.code == "assertion_invalid"
    assert _code(token, pair) == "assertion_invalid"


def test_alg_none_denied(pair: KeyPair) -> None:
    now = int(time.time())
    claims = {"iss": SUB, "sub": SUB, "aud": AUD, "iat": now, "exp": now + 60, "jti": "x" * 24}
    token = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims)}."
    with pytest.raises(AssertionError):
        sub_out_assertion(token)
    assert _code(token, pair) == "assertion_invalid"


def test_other_key(pair: KeyPair) -> None:
    assert _code(_token(KeyPair.new()), pair) == "assertion_invalid"


@pytest.mark.parametrize("typ", [None, "at+jwt"])
def test_typ_must_jwt_are(pair: KeyPair, typ: str | None) -> None:
    now = int(time.time())
    claims = {"iss": SUB, "sub": SUB, "aud": AUD, "iat": now, "exp": now + 60, "jti": "x" * 24}
    token = jwt.encode(claims, pair.private, algorithm=ALG, headers={"typ": typ})
    assert _code(token, pair) == "assertion_invalid"
    with pytest.raises(AssertionError):
        sub_out_assertion(token)


def test_aud_as_entries_denied(pair: KeyPair) -> None:
    # PyJWT accepteert een lijst die de audience bevat; het profiel eist één exacte URL.
    assert _code(_token(pair, aud=[AUD, "http://elders.test"]), pair) == "assertion_invalid"
    assert _code(_token(pair, aud=[AUD]), pair) == "assertion_invalid"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("iat", lambda now: f"{now}"),
        ("exp", lambda now: f"{now + 30}"),
        ("iat", lambda _: True),
        ("exp", lambda _: math.inf),
        ("iat", lambda _: math.nan),
        ("exp", lambda _: 10**400),
        ("iat", lambda _: -(10**400)),
    ],
    ids=[
        "iat-string",
        "exp-string",
        "iat-bool",
        "exp-oneindig",
        "iat-nan",
        "exp-large",
        "iat-klein",
    ],
)
def test_time_claims_must_numbers_are(
    pair: KeyPair, name: str, value: Callable[[int], Any]
) -> None:
    # RFC 7519 §2 NumericDate; PyJWT laat een numerieke string door, het profiel niet.
    token = _token(pair, **{name: value(int(time.time()))})
    assert _code(token, pair) == "assertion_invalid"


def _b64url(case_data: bytes) -> str:
    return base64.urlsafe_b64encode(case_data).rstrip(b"=").decode()


@pytest.mark.parametrize(
    ("mismatch", "message"),
    [
        ({"x": 1, "y": 2}, "base64url"),
        ({"x": "!!!", "y": "???"}, "base64url"),
        ({"x": _b64url(b"\x01" * 16)}, "base64url"),
        ({"x": _b64url(b"\x01" * 33)}, "base64url"),
        ({"y": _b64url(b"\x01" * 32)}, "geen geldige P-256"),
        ({"alg": "RS256"}, "alg ES256"),
        ({"use": "enc"}, "use sig"),
        ({"d": _b64url(b"\x01" * 32)}, "privé"),
    ],
    ids=[
        "numeriek",
        "no-base64url",
        "too-short",
        "too-lang",
        "not_value-op-the-curve",
        "alg",
        "use",
        "privé",
    ],
)
def test_unusable_jwk_denied(pair: KeyPair, mismatch: dict[str, Any], message: str) -> None:
    jwk = {**json.loads(pair.public_jwk()), **mismatch}
    with pytest.raises(ValueError, match=message):
        verify_jwk(json.dumps(jwk))


_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


@pytest.mark.parametrize(
    "forgery",
    [
        lambda x: "é" + x,
        lambda x: x + "=",
        lambda x: x[:20] + "\n" + x[20:],
        lambda x: x.replace("-", "+").replace("_", "/"),
        lambda x: x[:-1] + _ALPHABET[_ALPHABET.index(x[-1]) ^ 1],
    ],
    ids=["not_value-ascii", "padding", "regeleinde", "default-base64", "not_value-canonical"],
)
def test_jwk_coordinate_only_in_canonical_base64url(
    pair: KeyPair, forgery: Callable[[str], str]
) -> None:
    # PyJWT decodeert al deze varianten naar dezelfde 32 bytes; het profiel kent één vorm.
    jwk = json.loads(pair.public_jwk())
    if forgery(jwk["x"]) == jwk["x"]:
        jwk["x"] = _b64url(b"\xfb" * 32)  # bevat zeker '-' of '_', zodat de variant verschilt
    jwk["x"] = forgery(jwk["x"])
    with pytest.raises(ValueError, match="base64url"):
        verify_jwk(json.dumps(jwk))


def test_jwk_without_alg_and_use_is_usable(pair: KeyPair) -> None:
    jwk = {k: v for k, v in json.loads(pair.public_jwk()).items() if k not in ("alg", "use")}
    assert verify_jwk(json.dumps(jwk)) == jwk
