"""TP-Link Archer VR / older DSL gateways (the ``/cgi`` data model) — EXPERIMENTAL.

Older TP-Link gateways (Archer VR300/VR600/VR900/VR1600v, older C-series) do
*not* use the LuCI JSON web UI handled by :mod:`nbn_watch.routers.tplink_archer`.
Their web UI (``/js/encrypt.js`` + jQuery 1.8, ``jquery.tpInput``) talks to a
``POST /cgi?<op>=<n>`` endpoint using TP-Link's text data-model format::

    request body:  [WAN_PPP_CONN#2,1,1,0,0,0#0,0,0,0,0,0]0,0\r\n
    response body: [2,1,1,0,0,0]0\n
                   connectionStatus=Connected\n
                   connectionType=IP_Routed\n
                   externalIPAddress=...\n
                   lastConnectionError=ERROR_NONE\n
                   [error]0

The WAN connection objects carry the NBN up/down signal: an enabled instance
with ``connectionStatus=Connected`` and ``lastConnectionError=ERROR_NONE`` means
the link is up. USB 3G/4G WAN instances (``dhcp_USB_4G`` / ``ppp_USB_3G``) are the
mobile backup, if one is active.

The **status read** here was reconstructed from a real Archer VR1600v diagnostic
capture (nbn-watch issue #2) and is exercised against those exact bytes in the
test-suite. The **login** handshake was not in that capture, so it is built
clean-room from public descriptions of the ``/cgi/getParm`` + RSA scheme and is
**not yet confirmed on a real modem** — please report results. Default admin
passwords are tried when none is set. The RSA lives in
:mod:`nbn_watch.routers._crypto` (pure Python, no new deps).
"""

from __future__ import annotations

import base64
import contextlib
import re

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

_UP = "connected"
_OK_ERRORS = {"", "ERROR_NONE"}
_MOBILE_HINTS = ("usb", "3g", "4g", "lte", "wwan", "cellular")
_NN = re.compile(r'nn\s*=\s*["\']([0-9a-fA-F]+)["\']')
_EE = re.compile(r'ee\s*=\s*["\']([0-9a-fA-F]+)["\']')

# The WAN objects to read, in request order. The group id in the response is the
# object's position here, so parsing maps a group back to its object name.
_WAN_OBJECTS = (
    "WAN_IP_CONN",
    "WAN_PPP_CONN",
)
_WAN_ATTRS = (
    "enable",
    "connectionStatus",
    "connectionType",
    "externalIPAddress",
    "lastConnectionError",
    "name",
    "X_TP_IfName",
)


def parse_cgi(text: str) -> dict[int, list[dict[str, str]]]:
    """Parse a ``/cgi`` data-model response into ``{group_id: [instance, ...]}``.

    Each instance is a dict of its ``attr=value`` lines plus ``_index`` (the
    bracketed index path). ``[error]`` / ``[token]`` markers are skipped.
    """
    groups: dict[int, list[dict[str, str]]] = {}
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("["):
            end = line.find("]")
            if end == -1:
                continue
            inner, rest = line[1:end], line[end + 1 :].strip()
            if inner in ("error", "token"):
                current = None
                continue
            try:
                gid = int(rest)
            except ValueError:
                current = None
                continue
            current = {"_index": inner}
            groups.setdefault(gid, []).append(current)
        elif "=" in line and current is not None:
            key, value = line.split("=", 1)
            current[key.strip()] = value.strip()
    return groups


def _label(inst: dict[str, str]) -> str:
    name = (inst.get("name") or "").lower()
    conn = (inst.get("connectionType") or "").lower()
    if "pppoe" in name:
        return "NBN (PPPoE)"
    if "pppoa" in name:
        return "NBN (PPPoA)"
    if "ipoe" in name or "dhcp" in name:
        return "NBN (IPoE)"
    if "static" in name:
        return "NBN (static)"
    if "routed" in conn:
        return "NBN"
    return "NBN"


def live_from_wan(groups: dict[int, list[dict[str, str]]]) -> RouterLive | None:
    """Pick the active WAN instance and map it to a :class:`RouterLive`."""
    instances = [inst for group in groups.values() for inst in group]
    reporting = [i for i in instances if "connectionStatus" in i]
    if not reporting:
        return None
    enabled = [i for i in reporting if i.get("enable") == "1"]
    pool = enabled or reporting
    pick = next((i for i in pool if i.get("connectionStatus", "").lower() == _UP), pool[0])

    status = pick.get("connectionStatus", "").lower()
    error = pick.get("lastConnectionError", "").upper()
    has_ip = (pick.get("externalIPAddress") or "").strip() not in ("", "0.0.0.0", "::")
    up = status == _UP and error in _OK_ERRORS and (has_ip or not pick.get("externalIPAddress"))

    name = (pick.get("name") or pick.get("X_TP_IfName") or "").lower()
    on_mobile = up and any(hint in name for hint in _MOBILE_HINTS)
    return RouterLive(
        connection_type="Mobile backup" if on_mobile else _label(pick),
        on_mobile=on_mobile,
        nbn_connected=up and not on_mobile,
        mobile_up=on_mobile,
    )


class TpLinkVr(Driver):
    id = "tplink_vr"
    name = "TP-Link Archer VR / DSL gateway"
    isp = ""
    experimental = True
    default_user = "admin"
    default_passwords = ("admin",)
    password_hint = 'The router admin password (not the Wi-Fi key). Older units default to "admin".'

    def matches(self, fp: Fingerprint) -> bool:
        text = fp.text
        if "deco" in text:
            return False
        luci = "/cgi-bin/luci" in text or "stok=" in text or "tplinkcipher" in text
        if luci:  # that is the modern web UI -> TpLinkArcher handles it
            return False
        branded = "tp-link" in text or "tplink" in text
        old_ui = (
            "/cgi/login" in text
            or "/cgi/getparm" in text
            or "jquery.tpinput" in text
            or "/js/encrypt.js" in text
            or "jquery-1.8" in text
            or "locale/language.js" in text
        )
        model_vr = bool(re.search(r"\b(archer[_ ]?vr|vr\d{3}|td-?w\d|vn\d{3})", text))
        return (branded and (old_ui or model_vr)) or (old_ui and model_vr)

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

    # --- login + read ---

    def _login_and_read(
        self, s: niquests.Session, host: str, user: str, password: str
    ) -> RouterLive:
        base = f"http://{host}"
        self._login(s, base, user, password)
        try:
            data = self._read_wan(s, base)
        finally:
            self._logout(s, base)
        live = live_from_wan(data)
        if live is None:
            raise RouterError("logged in, but no WAN status was returned")
        return live

    def _login(self, s: niquests.Session, base: str, user: str, password: str) -> None:
        headers = {"Referer": f"{base}/"}
        parm = s.post(f"{base}/cgi/getParm", headers=headers, timeout=10).text or ""
        nn, ee = _NN.search(parm), _EE.search(parm)
        if not (nn and ee):
            raise RouterError("login key (getParm) not found")
        modulus, exponent = int(nn.group(1), 16), int(ee.group(1), 16)
        chunk = max((modulus.bit_length() + 7) // 8 - 11, 1)
        pw_cipher = _crypto.rsa_encrypt_long(password.encode(), modulus, exponent, chunk)
        token = base64.b64encode(f"{user}:{pw_cipher}".encode()).decode()
        login_headers = {**headers, "Cookie": f"Authorization=Basic {token}"}
        resp = s.post(f"{base}/cgi/login", headers=login_headers, timeout=10)
        body = (resp.text or "").lower()
        rejected = (
            resp.status_code in (401, 403)
            or "[error]1" in body
            or '"errorcode"' in body
            or "login failed" in body
        )
        if rejected:
            raise LoginError("the modem rejected the admin password")

    def _read_wan(self, s: niquests.Session, base: str) -> dict[int, list[dict[str, str]]]:
        body_parts = []
        for i, obj in enumerate(_WAN_OBJECTS):
            attrs = "\r\n".join(_WAN_ATTRS)
            body_parts.append(
                f"[{obj}#0,0,0,0,0,0#0,0,0,0,0,0]{i},{len(_WAN_ATTRS)}\r\n{attrs}\r\n"
            )
        query = "&".join(f"5={i}" for i in range(len(_WAN_OBJECTS)))  # op 5 = get-all
        headers = {"Referer": f"{base}/", "Content-Type": "text/plain"}
        resp = s.post(f"{base}/cgi?{query}", data="".join(body_parts), headers=headers, timeout=10)
        return parse_cgi(resp.text or "")

    def _logout(self, s: niquests.Session, base: str) -> None:
        # best effort: frees the modem's single admin session for the user's browser
        with contextlib.suppress(niquests.RequestException, RouterError):
            s.post(f"{base}/cgi/logout", headers={"Referer": f"{base}/"}, timeout=10)
