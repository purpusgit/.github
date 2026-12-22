#!/usr/bin/env python3
"""G-SIGN-1 and G-SIGN-2: Google sign-in works on a Play install only if Play's app-signing SHA-1 is registered.

An app installed from Google Play is signed by Play's own app-signing key, not by our upload key, so its Android
sign-in client (google-services.json, oauth_client type 1) must carry Play's SHA-1. Japa QA and Deals Door dev
registered only the upload key and Google sign-in failed on every Play install
(RCA: specs infra-e2e/current-plan/rca-2026-12-23-play-signing-fingerprint.md).

  upload  --package P [--version-code N] --google-services F  (no N: the newest bundle)   G-SIGN-1, after a Play upload: Play's cert for that
                                                             version must be registered for P in F. Refuses.
  config  --google-services F [F ...]                        G-SIGN-2, on a google-services.json change: every
                                                             Android client must list Play's SHA-1 for its package
                                                             (newest bundle). A package with no bundle, or not on
                                                             our Play account, is listed as pending, not refused.

Read only on Play: an edit is opened only to list bundles and is deleted at once. Env PLAY_SA_FILE: the Play service
account JSON. Prints public certificate hashes only. Core from A2-IAC-00's play_sign.py (sandbox box, 23 Dec).
"""
import argparse
import base64
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications/"


class PlayError(Exception):
    def __init__(self, status, where, body=""):
        super().__init__(f"HTTP {status} {where} {body}")
        self.status = status


def norm(h):
    return (h or "").replace(":", "").strip().lower()


def registered_sha1s(google_services_paths):
    """{package: set(sha1)} of the Android sign-in clients (oauth_client type 1) in the given files."""
    out = {}
    for p in google_services_paths:
        with open(p) as f:
            d = json.load(f)
        for c in d.get("client", []):
            pkg = c.get("client_info", {}).get("android_client_info", {}).get("package_name")
            if not pkg:
                continue
            s = out.setdefault(pkg, set())
            for o in c.get("oauth_client", []):
                if o.get("client_type") == 1 and o.get("android_info", {}).get("certificate_hash"):
                    s.add(norm(o["android_info"]["certificate_hash"]))
    return out


def verdict(pkg, play, registered):
    """play: None (no bundle / not on Play) or (vc, sha1, sha256). Returns (ok, line)."""
    if play is None:
        return True, f"PENDING {pkg}: no bundle on Play yet; register Play's SHA-1 the day the first bundle is uploaded"
    vc, sha1, _ = play
    if not sha1:
        return False, f"FAIL {pkg} versionCode {vc}: could not read Play's signing certificate"
    if sha1 in registered:
        return True, f"OK {pkg} versionCode {vc}: Play's SHA-1 {sha1} is registered"
    have = ", ".join(sorted(registered)) or "none"
    return False, (f"FAIL {pkg} versionCode {vc}: Play signs with SHA-1 {sha1}, registered: {have}. "
                   "Add an Android OAuth client with Play's SHA-1 (Firebase/GCP) and refresh google-services.json.")


class Play:
    def __init__(self, sa_file):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        with open(sa_file) as f:
            sa = json.load(f)
        pk = serialization.load_pem_private_key(sa["private_key"].encode(), None)
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=")
        now = int(time.time())
        seg = b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()) + b"." + b64(json.dumps({
            "iss": sa["client_email"], "scope": "https://www.googleapis.com/auth/androidpublisher",
            "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 600}).encode())
        jwt = seg + b"." + b64(pk.sign(seg, padding.PKCS1v15(), hashes.SHA256()))
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=urllib.parse.urlencode(
            {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": jwt.decode()}).encode())
        self.tok = json.load(urllib.request.urlopen(req, timeout=60))["access_token"]

    def api(self, method, path, raw=False):
        h = {"Authorization": "Bearer " + self.tok}
        if method == "POST":
            h["Content-Length"] = "0"
        try:
            x = urllib.request.urlopen(urllib.request.Request(API + path, method=method, headers=h), timeout=120).read()
        except urllib.error.HTTPError as e:
            raise PlayError(e.code, path.split("?")[0], e.read(200).decode("utf-8", "replace"))
        return x if raw else (json.loads(x) if x else {})

    def newest_bundle(self, pkg):
        ed = self.api("POST", f"{pkg}/edits")["id"]
        try:
            bs = self.api("GET", f"{pkg}/edits/{ed}/bundles").get("bundles", [])
        finally:
            self.api("DELETE", f"{pkg}/edits/{ed}")
        return max((b["versionCode"] for b in bs), default=None)

    def signing_cert(self, pkg, vc):
        """(vc, sha1, sha256) of the key Play signs versionCode vc with, read from Play's generated base APK."""
        g = self.api("GET", f"{pkg}/generatedApks/{vc}").get("generatedApks", [])
        for s in g:
            sha256_api = norm(s.get("certificateSha256Hash"))
            u = next((x for x in s.get("generatedSplitApks", []) if x.get("moduleName") in (None, "base")), {})
            dl = u.get("downloadId") or (s.get("generatedUniversalApk") or {}).get("downloadId")
            if not dl:
                continue
            apk = self.api("GET", f"{pkg}/generatedApks/{vc}/downloads/{urllib.parse.quote(dl)}:download?alt=media",
                           raw=True)
            for der in apk_certs(apk):
                if not sha256_api or hashlib.sha256(der).hexdigest() == sha256_api:
                    return vc, hashlib.sha1(der).hexdigest(), hashlib.sha256(der).hexdigest()
        return vc, "", ""


def apk_certs(apk_bytes):
    from androguard.core.apk import APK
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "base.apk")
        with open(f, "wb") as fh:
            fh.write(apk_bytes)
        a = APK(f)
        return a.get_certificates_der_v3() or a.get_certificates_der_v2() or \
            [a.get_certificate_der(x) for x in a.get_signature_names()]


def play_state(play, pkg, vc=None):
    try:
        vc = vc or play.newest_bundle(pkg)
    except PlayError as e:
        if e.status == 404:
            return None
        raise
    return None if vc is None else play.signing_cert(pkg, vc)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["upload", "config"])
    ap.add_argument("--package")
    ap.add_argument("--version-code", type=int)
    ap.add_argument("--google-services", nargs="+", required=True)
    a = ap.parse_args(argv)
    reg = registered_sha1s(a.google_services)
    play = Play(os.environ["PLAY_SA_FILE"])
    lines, ok = [], True
    if a.mode == "upload":
        if not a.package:
            ap.error("upload needs --package")
        if a.package not in reg:
            ok, lines = False, [f"FAIL {a.package}: no Android client for it in {' '.join(a.google_services)}"]
        else:
            # No --version-code: the newest bundle, which right after an upload is the one just uploaded. Unlike
            # config mode, no bundle here is a failure: the step runs only after an upload.
            vc = a.version_code or play.newest_bundle(a.package)
            if vc is None:
                ok, lines = False, [f"FAIL {a.package}: no bundle on Play after the upload"]
            else:
                good, line = verdict(a.package, play.signing_cert(a.package, vc), reg[a.package])
                ok, lines = good, [line]
    else:
        for pkg in sorted(reg):
            good, line = verdict(pkg, play_state(play, pkg), reg[pkg])
            ok &= good
            lines.append(line)
    text = "\n".join(lines)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"## G-SIGN ({a.mode}): Play app-signing certificate vs registered sign-in clients\n\n"
                    + "\n".join(f"- {l}" for l in lines) + "\n")
    for l in lines:
        if l.startswith("FAIL"):
            print(f"::error::{l}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
