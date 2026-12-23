"""Minimal S3 client (signature v4, standard library), to try the keys outside DuckDB."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from b0lib import Stand


def call(stand: Stand, key: str, secret: str, method: str, path: str, query: dict[str, str] | None = None, body: bytes = b"") -> tuple[int, bytes]:
    """``path`` = object key in the bucket of the stand ('' = the bucket)."""
    s3 = stand["s3"]
    now = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    uri = urllib.parse.quote(f"/{s3['bucket']}" + (f"/{path}" if path else ""))
    qs = "&".join(f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}" for k, v in sorted((query or {}).items()))
    digest = hashlib.sha256(body).hexdigest()
    headers = {"host": s3["endpoint"], "x-amz-content-sha256": digest, "x-amz-date": now}
    signed = ";".join(sorted(headers))
    canonical = "\n".join([method, uri, qs, *(f"{k}:{headers[k]}" for k in sorted(headers)), "", signed, digest])
    scope = f"{now[:8]}/{s3['region']}/s3/aws4_request"
    text = "\n".join(["AWS4-HMAC-SHA256", now, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = f"AWS4{secret}".encode()
    for part in (now[:8], s3["region"], "s3", "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(k, text.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = f"AWS4-HMAC-SHA256 Credential={key}/{scope}, SignedHeaders={signed}, Signature={signature}"
    req = urllib.request.Request(f"http://{s3['endpoint']}{uri}" + (f"?{qs}" if qs else ""), data=body or None, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def listing(stand: Stand, key: str, secret: str, prefix: str) -> tuple[int, list[str]]:
    names: list[str] = []
    token = ""
    while True:
        q = {"list-type": "2", "prefix": prefix, "max-keys": "1000"}
        if token:
            q["continuation-token"] = token
        status, body = call(stand, key, secret, "GET", "", q)
        if status != 200:
            return status, names
        root = ET.fromstring(body)
        ns = root.tag.split("}")[0] + "}" if "}" in root.tag else ""
        names += [e.text or "" for e in root.iter(f"{ns}Key")]
        token = root.findtext(f"{ns}NextContinuationToken") or ""
        if not token:
            return status, names
