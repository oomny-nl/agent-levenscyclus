"""Agent-assertie: zelfondertekend JWT (ES256) waarmee een agent zich bij de poort identificeert.

Eigen profiel, geïnspireerd op RFC 7523 §2.2: `iss == sub == SCIM-id`, `aud` = canonieke URL van de
poort, `iat`, `exp` (hoogstens 60 s na `iat`) en een unieke `jti`. De sleutel komt uitsluitend uit
het SCIM-record van `sub`; headerverwijzingen (`jku`, `x5u`, `x5c`, `kid`) worden genegeerd.
"""

from __future__ import annotations

import base64
import json
import math
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from jwt.algorithms import ECAlgorithm

ALG = "ES256"
MAX_VALIDITY = 60
JTI_MIN, JTI_MAX = 16, 128
# Een P-256-coördinaat is 32 bytes (RFC 7518 §6.2.1.2), base64url zonder padding: 43 tekens.
_COORDINATE = re.compile(r"[A-Za-z0-9_-]{43}")


class AssertionError(Exception):
    """Ongeldige assertie; `code` is de machineleesbare reden."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class KeyPair:
    """P-256-sleutelpaar van een agent."""

    private: ec.EllipticCurvePrivateKey

    @classmethod
    def new(cls) -> KeyPair:
        """Genereer een vers sleutelpaar."""
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @classmethod
    def out_pem(cls, pem: bytes) -> KeyPair:
        """Laad een privésleutel uit PEM."""
        key = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise TypeError("sleutel is geen EC-sleutel")
        return cls(key)

    def pem(self) -> bytes:
        """Privésleutel als PEM (PKCS#8, onversleuteld; alleen voor de demo-volumes)."""
        return self.private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    def public_jwk(self) -> str:
        """Publieke sleutel als JWK-JSON, zoals hij in het SCIM-record komt."""
        jwk = json.loads(ECAlgorithm.to_jwk(self.private.public_key()))
        jwk["alg"] = ALG
        jwk["use"] = "sig"
        return json.dumps(jwk, sort_keys=True)

    def assertion(self, sub: str, aud: str, validity: int = MAX_VALIDITY) -> str:
        """Maak een assertie voor één verzoek.

        Args:
            sub: SCIM-id van de agent (ook `iss`).
            aud: Canonieke URL van de poort.
            geldigheid: Levensduur in seconden (hoogstens 60).
        """
        now = int(time.time())
        claims = {
            "iss": sub,
            "sub": sub,
            "aud": aud,
            "iat": now,
            "exp": now + min(validity, MAX_VALIDITY),
            "jti": secrets.token_urlsafe(24),
        }
        return jwt.encode(claims, self.private, algorithm=ALG, headers={"typ": "JWT"})


def verify_jwk(text: str) -> dict[str, Any]:
    """Controleer dat een `publiekeSleutel` een bruikbare publieke P-256-JWK is.

    De sleutel wordt echt opgebouwd (RFC 7518 §6.2.1): `x` en `y` moeten canonieke
    base64url-strings zonder padding van 32 bytes zijn (RFC 7515 §2) en samen een punt op de
    kromme vormen. De decoder van PyJWT slaat tekens buiten het alfabet en padding stil over;
    daarom wordt de vorm vooraf exact gecontroleerd. `alg` en `use` zijn optioneel, maar als ze
    er staan moeten ze `ES256` en `sig` zijn.

    Returns:
        De JWK als dict.

    Raises:
        ValueError: Bij ongeldige JSON, een ander sleuteltype, een andere kromme, een
            privé-onderdeel, onbruikbare coördinaten of tegenstrijdige metadata.
    """
    try:
        jwk = json.loads(text)
    except ValueError as error:
        raise ValueError(f"publiekeSleutel is geen JSON: {error}") from error
    if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise ValueError("publiekeSleutel moet een JWK zijn met kty EC en crv P-256")
    if "d" in jwk:
        raise ValueError("publiekeSleutel bevat een privé-onderdeel (d)")
    if not all(_is_coordinate(jwk.get(c)) for c in ("x", "y")):
        raise ValueError(
            "publiekeSleutel: x en y moeten base64url-strings zonder padding van 32 bytes zijn"
        )
    if jwk.get("alg", ALG) != ALG or jwk.get("use", "sig") != "sig":
        raise ValueError(f"publiekeSleutel is alleen bruikbaar met alg {ALG} en use sig")
    try:
        key = ECAlgorithm.from_jwk(jwk)
    except (jwt.InvalidKeyError, ValueError) as error:
        raise ValueError(f"publiekeSleutel is geen geldige P-256-sleutel: {error}") from error
    if not isinstance(key, EllipticCurvePublicKey):
        raise ValueError("publiekeSleutel is geen publieke sleutel")
    return jwk


def _is_coordinate(value: Any) -> bool:
    """Of een waarde de enige base64url-vorm zonder padding van 32 bytes is."""
    if not isinstance(value, str) or not _COORDINATE.fullmatch(value):
        return False
    back = base64.urlsafe_b64encode(base64.urlsafe_b64decode(value + "="))
    return back.rstrip(b"=").decode() == value


def sub_out_assertion(token: str) -> str:
    """Lees `sub` zonder verificatie, om het SCIM-record op te halen.

    Raises:
        AssertieFout: Als het token niet te lezen is of `iss` en `sub` niet kloppen.
    """
    try:
        header = jwt.get_unverified_header(token)
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError as error:
        raise AssertionError("assertion_invalid", f"assertie onleesbaar: {error}") from error
    _verify_header(header)
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub or claims.get("iss") != sub:
        raise AssertionError("assertion_invalid", "iss en sub moeten aanwezig en gelijk zijn")
    return sub


def _verify_header(header: dict[str, Any]) -> None:
    if header.get("alg") != ALG:
        raise AssertionError("assertion_invalid", f"alg moet {ALG} zijn")
    if header.get("typ") != "JWT":
        raise AssertionError("assertion_invalid", "typ moet JWT zijn")


def _instant(claims: dict[str, Any], name: str) -> float:
    """Een `NumericDate` (RFC 7519 §2): een eindig JSON-getal.

    PyJWT laat bij `iat` en `exp` ook een numerieke string of een boolean door; daarmee rekenen
    zou een `TypeError` geven in plaats van een gelogde weigering. Een geheel getal buiten het
    bereik van een float (`10**400`) geeft bij omzetten een `OverflowError` en telt als oneindig.
    """
    value = claims[name]
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise AssertionError("assertion_invalid", f"{name} moet een getal zijn (NumericDate)")
    try:
        timestamp = float(value)
    except OverflowError:
        timestamp = math.inf
    if not math.isfinite(timestamp):
        raise AssertionError(
            "assertion_invalid", f"{name} moet een eindig getal zijn (NumericDate)"
        )
    return timestamp


def _verify_claims(claims: dict[str, Any], aud: str, max_skew: int) -> None:
    # PyJWT accepteert ook een lijst die `aud` bevat; het profiel eist precies één URL.
    if not isinstance(claims["aud"], str) or claims["aud"] != aud:
        raise AssertionError("assertion_invalid", "aud moet precies de URL van de poort zijn")
    if claims["iss"] != claims["sub"]:
        raise AssertionError("assertion_invalid", "iss en sub verschillen")
    iat, exp = _instant(claims, "iat"), _instant(claims, "exp")
    if iat > time.time() + max_skew:
        raise AssertionError("assertion_invalid", "iat ligt in de toekomst")
    duration = exp - iat
    if not 0 < duration <= MAX_VALIDITY:
        raise AssertionError(
            "assertion_invalid", f"exp - iat moet tussen 1 en {MAX_VALIDITY} s zijn"
        )


def verify_assertion(token: str, jwk: str, aud: str, max_skew: int) -> dict[str, Any]:
    """Verifieer een assertie tegen de sleutel uit het SCIM-record.

    Args:
        token: Compact JWT uit de Authorization-header.
        jwk: `publiekeSleutel` uit het SCIM-record van `sub`.
        aud: Canonieke URL van de poort.
        max_skew: Toegestane klokafwijking in seconden.

    Returns:
        De geverifieerde claims.

    Raises:
        AssertieFout: Bij elke afwijking van het profiel.
    """
    try:
        _verify_header(jwt.get_unverified_header(token))
    except jwt.PyJWTError as error:
        raise AssertionError("assertion_invalid", f"assertie onleesbaar: {error}") from error
    try:
        key = ECAlgorithm.from_jwk(jwk)
        if not isinstance(key, EllipticCurvePublicKey):
            raise AssertionError("assertion_invalid", "publiekeSleutel is geen publieke sleutel")
        claims = jwt.decode(
            token,
            key,
            algorithms=[ALG],
            audience=aud,
            leeway=max_skew,
            options={"require": ["iss", "sub", "aud", "iat", "exp", "jti"]},
        )
    except jwt.ExpiredSignatureError as error:
        raise AssertionError("assertion_expired", "assertie is verlopen") from error
    except jwt.PyJWTError as error:
        raise AssertionError("assertion_invalid", f"assertie ongeldig: {error}") from error
    except ValueError as error:
        raise AssertionError("assertion_invalid", f"sleutel onbruikbaar: {error}") from error
    _verify_claims(claims, aud, max_skew)
    jti = claims["jti"]
    if not isinstance(jti, str) or not JTI_MIN <= len(jti) <= JTI_MAX:
        raise AssertionError("assertion_invalid", f"jti moet {JTI_MIN} tot {JTI_MAX} tekens zijn")
    return claims
