"""Provider callback signatures (rule 7): HMAC-SHA256 over the raw request body, in X-Signature.

The brief does not say how the digest is written, so both common forms are accepted:
    X-Signature: 3f1a...e9          (hex, either case)
    X-Signature: sha256=3f1a...e9   (prefixed, as GitHub and others send it)
Anything else, including an empty header, is rejected. The comparison is constant-time.
"""
import hashlib
import hmac


def sign(secret: str, raw: bytes) -> str:
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def verify(secret: str, raw: bytes, header: str | None) -> bool:
    if not header:
        return False
    given = header.strip()
    if given[:7].lower() == "sha256=":
        given = given[7:]
    return hmac.compare_digest(sign(secret, raw), given.lower())
