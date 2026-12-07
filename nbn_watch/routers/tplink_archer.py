"""TP-Link Archer / VR routers (the LuCI web UI) — EXPERIMENTAL.

Covers the web login used by current TP-Link home routers and NBN modem-routers
(Archer AX/C/VR, and Mercusys clones): the browser fetches an RSA public key,
encrypts the admin password with it, and — on older firmware — wraps the whole
exchange in an AES session it negotiates at login. Two variants are handled:

* **classic** (1024-bit key): RSA password + AES-128-CBC session, with a signed
  request body. Used by most Archer AX/C and VR units.
* **RSA-only** (2048-bit key, firmware 1.11.0+): the password is RSA-encrypted
  and posted directly; later requests are plain JSON.

TP-Link sells these as plain routers behind the NBN connection box, so there is
no mobile-backup state to read: "NBN" means the WAN/internet link is up. The
protocol was built from public descriptions of the TP-Link web UI (clean-room;
no GPL code reused) and is **not yet confirmed on a real modem** — please report
results. Default admin passwords are tried when none is set (see CONTRIBUTING).

The crypto lives in :mod:`nbn_watch.routers._crypto` (pure Python, no new deps).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import secrets
import sys
from typing import Any

import niquests

from ..util import redact
from . import _crypto
from .base import (
    Driver,
    Fingerprint,
    LoginError,
    RouterError,
    RouterLive,
    RouterReading,
    UnreachableError,
)

_STOK = "/cgi-bin/luci/;stok="
_UP = {"connected", "up", "1", "true", "online"}
_DOWN = {"disconnected", "down", "0", "false", "offline", "disconnecting"}
_CONN_LABELS = {
    "dhcp": "NBN (DHCP)",
    "static": "NBN (static)",
    "pppoe": "NBN (PPPoE)",
    "pppoa": "NBN (PPPoA)",
    "ipoe": "NBN (IPoE)",
    "l2tp": "NBN (L2TP)",
    "pptp": "NBN (PPTP)",
}


def _rand_hex(n_bytes: int) -> str:
    return secrets.token_bytes(n_bytes).hex()


def parse_keys(payload: dict[str, Any]) -> tuple[int, int]:
    """(modulus, exponent) from a ``form=keys`` response."""
    pair = (payload.get("data") or {}).get("password")
    if not (isinstance(pair, list) and len(pair) == 2):
        raise RouterError("login key not found")
    try:
        return int(str(pair[0]), 16), int(str(pair[1]), 16)
    except ValueError as e:
        raise RouterError("login key not readable") from e


def _sign(sign_string: str, modulus: int, exponent: int) -> str:
    return _crypto.rsa_encrypt_long(sign_string.encode(), modulus, exponent, chunk=53)


def parse_status(data: dict[str, Any]) -> RouterLive | None:
    """Map a merged TP-Link status ``data`` object to a :class:`RouterLive`."""
    if not data:
        return None
    ip = str(data.get("wan_ipv4_ipaddr") or data.get("wan_ip") or "").strip()
    has_ip = ip not in ("", "0.0.0.0")
    status = str(data.get("internet_status") or data.get("conn_status") or "").strip().lower()
    up = status in _UP or (status not in _DOWN and has_ip)
    conn = str(data.get("conn_type") or data.get("wan_ipv4_conntype") or "").strip().lower()
    return RouterLive(
        connection_type=_CONN_LABELS.get(conn, "NBN"),
        on_mobile=False,  # a plain router: no mobile backup to fail over to
        nbn_connected=up,
        mobile_up=False,
    )


class TpLinkArcher(Driver):
    id = "tplink_archer"
    name = "TP-Link Archer / VR"
    isp = ""
    experimental = True
    default_user = "admin"
    default_passwords = ("admin",)
    password_hint = 'The router admin password (not the Wi-Fi key). Older units default to "admin".'

    def matches(self, fp: Fingerprint) -> bool:
        text = fp.text
        if "deco" in text:  # the Deco mesh range is app/cloud only — not this driver
            return False
        # Older VR / DSL gateways speak the /cgi data model (see TpLinkVr), not
        # this LuCI JSON login — leave those to that driver instead of grabbing
        # every TP-Link box by brand alone.
        old_cgi = "/cgi/login" in text or "jquery.tpinput" in text or "/js/encrypt.js" in text
        if old_cgi:
            return False
        branded = "tp-link" in text or "tplink" in text or "mercusys" in text
        luci = (
            "/cgi-bin/luci" in text
            or "stok=" in text
            or "tplinkcipher" in text
            or "webpages/login" in text
        )
        modern_model = bool(re.search(r"archer\s*(ax|c\d|gx|air)|\bax\d{2,4}\b", text))
        return (branded or luci) and (luci or modern_model)

    def read(
        self, host: str, user: str, password: str, session: niquests.Session | None = None
    ) -> RouterReading:
        own = session is None
        s = session or niquests.Session()
        try:
            candidates = [password] + [p for p in self.default_passwords if p and p != password]
            last: LoginError | None = None
            for candidate in candidates:
                try:
                    live = self._login_and_read(s, host, user, candidate)
                    return RouterReading(live, [])
                except LoginError as e:
                    last = e  # try the next default, but never hammer the modem
            raise last or LoginError("the modem rejected the admin password")
        except niquests.RequestException as e:
            raise UnreachableError(f"modem unreachable: {redact(e)}") from e
        finally:
            if own:
                s.close()

    # --- login (picks the variant from the RSA key size) ---

    def _login_and_read(
        self, s: niquests.Session, host: str, user: str, password: str
    ) -> RouterLive:
        base = f"http://{host}"
        headers = {"Referer": f"{base}/webpages/index.html"}
        keys = self._query_json(s, f"{base}{_STOK}/login?form=keys", headers)
        modulus, exponent = parse_keys(keys)
        pw_hex = _crypto.rsa_pkcs1_encrypt(password.encode(), modulus, exponent)
        if (modulus.bit_length() + 7) // 8 >= 256:  # 2048-bit key -> RSA-only firmware
            stok, aes = self._login_rsa_only(s, base, headers, pw_hex), None
        else:
            stok, aes = self._login_aes(s, base, headers, user, password, pw_hex)
        try:
            data = self._status(s, base, stok, aes)
        finally:
            self._logout(s, base, stok, aes)
        live = parse_status(data)
        if live is None:
            raise RouterError("logged in, but no WAN status was returned")
        return live

    def _login_rsa_only(
        self, s: niquests.Session, base: str, headers: dict[str, str], pw_hex: str
    ) -> str:
        resp = s.post(
            f"{base}{_STOK}/login?form=login",
            data={"operation": "login", "password": pw_hex},
            headers=headers,
            timeout=10,
        )
        return self._stok(self._json(resp))

    def _login_aes(
        self,
        s: niquests.Session,
        base: str,
        headers: dict[str, str],
        user: str,
        password: str,
        pw_hex: str,
    ) -> tuple[str, _AesSession]:
        auth = self._query_json(s, f"{base}{_STOK}/login?form=auth", headers)
        info = auth.get("data") or {}
        sign_key = info.get("key")
        if not (isinstance(sign_key, list) and len(sign_key) == 2):
            raise RouterError("login signing key not found")
        nn, ee = int(str(sign_key[0]), 16), int(str(sign_key[1]), 16)
        try:
            seq = int(str(info.get("seq")))
        except (TypeError, ValueError) as e:
            raise RouterError("login sequence not found") from e
        pw_hash = hashlib.md5(f"{user}{password}".encode()).hexdigest()  # noqa: S324 - modem protocol
        aes = _AesSession(_rand_hex(8).encode(), _rand_hex(8).encode(), nn, ee, seq, pw_hash)
        data_b64 = aes.encrypt(f"operation=login&password={pw_hex}&confirm=true")
        sign = aes.sign(len(data_b64), login=True)
        resp = s.post(
            f"{base}{_STOK}/login?form=login",
            data={"sign": sign, "data": data_b64},
            headers=headers,
            timeout=10,
        )
        return self._stok(aes.decrypt_response(resp.text or "")), aes

    def _status(
        self, s: niquests.Session, base: str, stok: str, aes: _AesSession | None
    ) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        for form in ("internet", "all"):
            path = f"{base}{_STOK}{stok}/admin/status?form={form}"
            try:
                body = self._request(s, path, aes)
            except (niquests.RequestException, RouterError) as e:
                print(f"tp-link status '{form}' unavailable: {redact(e)}", file=sys.stderr)
                continue
            if isinstance(body.get("data"), dict):
                merged.update(body["data"])
        return merged

    def _logout(self, s: niquests.Session, base: str, stok: str, aes: _AesSession | None) -> None:
        # best effort: frees TP-Link's single admin session for the user's browser
        with contextlib.suppress(niquests.RequestException, RouterError):
            self._request(s, f"{base}{_STOK}{stok}/admin/system?form=logout", aes)

    # --- HTTP helpers ---

    def _request(self, s: niquests.Session, url: str, aes: _AesSession | None) -> dict[str, Any]:
        headers = {"Referer": url.split("/cgi-bin", 1)[0] + "/webpages/index.html"}
        if aes is None:
            return self._json(s.post(url, data={"operation": "read"}, headers=headers, timeout=10))
        data_b64 = aes.encrypt(json.dumps({"operation": "read"}))
        sign = aes.sign(len(data_b64), login=False)
        resp = s.post(url, data={"sign": sign, "data": data_b64}, headers=headers, timeout=10)
        return aes.decrypt_response(resp.text or "")

    def _query_json(self, s: niquests.Session, url: str, headers: dict[str, str]) -> dict[str, Any]:
        return self._json(s.post(url, params={"operation": "read"}, headers=headers, timeout=10))

    def _json(self, resp: niquests.Response) -> dict[str, Any]:
        try:
            data = resp.json()
        except ValueError as e:
            raise RouterError("unexpected modem response") from e
        if not isinstance(data, dict):
            raise RouterError("unexpected modem response")
        return data

    def _stok(self, payload: dict[str, Any]) -> str:
        if not payload.get("success", True):
            raise LoginError("the modem rejected the admin password")
        stok = (payload.get("data") or {}).get("stok")
        if not stok:
            raise LoginError("the modem rejected the admin password")
        return str(stok)


class _AesSession:
    """The AES-CBC + RSA-signed request wrapper used by the classic web UI."""

    def __init__(
        self, key: bytes, iv: bytes, sign_n: int, sign_e: int, seq: int, pw_hash: str
    ) -> None:
        self.key, self.iv = key, iv
        self.sign_n, self.sign_e, self.seq, self.hash = sign_n, sign_e, seq, pw_hash

    def encrypt(self, plaintext: str) -> str:
        return base64.b64encode(
            _crypto.aes_cbc_encrypt(plaintext.encode(), self.key, self.iv)
        ).decode()

    def sign(self, data_len: int, *, login: bool) -> str:
        head = f"k={self.key.decode()}&i={self.iv.decode()}&" if login else ""
        return _sign(f"{head}h={self.hash}&s={self.seq + data_len}", self.sign_n, self.sign_e)

    def decrypt_response(self, text: str) -> dict[str, Any]:
        try:
            outer = json.loads(text)
            inner = _crypto.aes_cbc_decrypt(base64.b64decode(outer["data"]), self.key, self.iv)
            data = json.loads(inner)
        except (ValueError, KeyError) as e:
            raise RouterError("could not decrypt the modem response") from e
        if not isinstance(data, dict):
            raise RouterError("could not decrypt the modem response")
        return data
