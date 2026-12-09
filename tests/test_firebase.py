import base64
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from crm_shared.firebase import InvalidToken, verify_id_token

PROJECT = "genesisv1-uat"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def b64(d):
    return base64.urlsafe_b64encode(d).rstrip(b"=").decode()


def make_token(key=KEY, kid="k1", **claims):
    now = int(time.time())
    body = {"aud": PROJECT, "iss": f"https://securetoken.google.com/{PROJECT}", "sub": "uid-1",
            "iat": now, "exp": now + 3600, "auth_time": now,
            "firebase": {"sign_in_provider": "password"}, "email_verified": True, **claims}
    head = b64(json.dumps({"alg": "RS256", "kid": kid}).encode())
    payload = b64(json.dumps(body).encode())
    sig = key.sign(f"{head}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{payload}.{b64(sig)}"


def lookup(kid):
    if kid != "k1":
        raise InvalidToken("unknown key id")
    n = KEY.public_key().public_numbers()
    return n.n, n.e


def test_valid_token():
    assert verify_id_token(make_token(), PROJECT, key_lookup=lookup)["sub"] == "uid-1"


@pytest.mark.parametrize("token_kwargs", [
    {"key": OTHER},                                   # signed by someone else
    {"aud": "another-project"},
    {"iss": "https://evil.example"},
    {"exp": int(time.time()) - 3600},
    {"sub": ""},
    {"email_verified": False},                        # email sign-in without verified email
    {"kid": "unknown"},
])
def test_rejected(token_kwargs):
    with pytest.raises(InvalidToken):
        verify_id_token(make_token(**token_kwargs), PROJECT, key_lookup=lookup)


def test_phone_custom_token_needs_no_email():
    token = make_token(email_verified=False, firebase={"sign_in_provider": "custom"})
    assert verify_id_token(token, PROJECT, key_lookup=lookup)


def test_tampered_payload():
    h, p, s = make_token().split(".")
    claims = json.loads(base64.urlsafe_b64decode(p + "=="))
    claims["sub"] = "someone-else"
    with pytest.raises(InvalidToken):
        verify_id_token(f"{h}.{b64(json.dumps(claims).encode())}.{s}", PROJECT, key_lookup=lookup)


def test_alg_none_rejected():
    h = b64(json.dumps({"alg": "none", "kid": "k1"}).encode())
    p = make_token().split(".")[1]
    with pytest.raises(InvalidToken):
        verify_id_token(f"{h}.{p}.", PROJECT, key_lookup=lookup)


def test_unverified_email_allowed_when_switched_off():
    token = make_token(email_verified=False)
    assert verify_id_token(token, PROJECT, key_lookup=lookup, require_verified_email=False)["sub"] == "uid-1"
