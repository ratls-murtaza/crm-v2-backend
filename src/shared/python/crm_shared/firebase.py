"""Verify Firebase ID tokens with Google's public keys. Pure Python (no third-party
packages), so `sam build` works on Windows without Docker.

RS256 = RSASSA-PKCS1-v1_5 with SHA-256. We rebuild the exact expected encoding and
compare it in constant time, so there is no ASN.1 parsing of attacker-controlled data.
"""

import base64
import hashlib
import hmac
import json
import re
import time
import urllib.request

JWKS_URL = "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
LEEWAY = 60  # seconds of clock skew allowed

_keys = {"expires": 0, "keys": {}}


class InvalidToken(Exception):
    pass


def _b64url(data):
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _fetch_keys():
    with urllib.request.urlopen(JWKS_URL, timeout=5) as resp:
        body = json.loads(resp.read())
        cache_control = resp.headers.get("Cache-Control", "")
    m = re.search(r"max-age=(\d+)", cache_control)
    max_age = int(m.group(1)) if m else 3600
    keys = {}
    for k in body.get("keys", []):
        if k.get("kty") == "RSA":
            keys[k["kid"]] = (int.from_bytes(_b64url(k["n"]), "big"), int.from_bytes(_b64url(k["e"]), "big"))
    return keys, max_age


def get_key(kid, fetch=_fetch_keys):
    now = time.time()
    if now >= _keys["expires"] or kid not in _keys["keys"]:
        keys, max_age = fetch()
        _keys.update(keys=keys, expires=now + max_age)
    if kid not in _keys["keys"]:
        raise InvalidToken("unknown key id")
    return _keys["keys"][kid]


def rs256_verify(message, signature, n, e):
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = _SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    if k < len(t) + 11:
        return False
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


def verify_id_token(token, project_id, now=None, key_lookup=get_key, require_verified_email=True):
    """Return the token's claims, or raise InvalidToken.

    require_verified_email=False skips the verified-email rule (dev environments with
    test accounts). Users are matched by Firebase UID, never by email, either way.
    """
    if not token or token.count(".") != 2:
        raise InvalidToken("malformed token")
    h64, p64, s64 = token.split(".")
    try:
        header = json.loads(_b64url(h64))
        claims = json.loads(_b64url(p64))
        signature = _b64url(s64)
    except ValueError:
        raise InvalidToken("malformed token")
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise InvalidToken("wrong algorithm")
    n, e = key_lookup(header["kid"])
    if not rs256_verify(f"{h64}.{p64}".encode(), signature, n, e):
        raise InvalidToken("bad signature")

    now = now or time.time()
    if claims.get("aud") != project_id:
        raise InvalidToken("wrong audience")
    if claims.get("iss") != f"https://securetoken.google.com/{project_id}":
        raise InvalidToken("wrong issuer")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub or len(sub) > 128:
        raise InvalidToken("no subject")
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < now - LEEWAY:
        raise InvalidToken("expired")
    if not isinstance(claims.get("iat"), (int, float)) or claims["iat"] > now + LEEWAY:
        raise InvalidToken("issued in the future")
    if claims.get("auth_time", 0) > now + LEEWAY:
        raise InvalidToken("auth_time in the future")
    # Email and Google sign-ins must have a verified email (design doc section 5).
    provider = (claims.get("firebase") or {}).get("sign_in_provider")
    if require_verified_email and provider in ("password", "google.com") and not claims.get("email_verified"):
        raise InvalidToken("email not verified")
    return claims
