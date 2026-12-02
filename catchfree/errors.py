"""Faults, and how to say them in English.

Apache XML-RPC puts the Java exception class name in faultString, so the class
name is the reliable discriminator. The numeric code is coarse -- 1100 covers
both a genuine internal error and the decommissioned as.pro stub. PROTOCOL.md
section 2 has the observed codes.
"""

import re
from typing import NamedTuple, Optional


class Fault(NamedTuple):
    code: Optional[int]
    name: str
    message: str
    hint: str
    raw: str


class Talk2MError(Exception):
    """Anything the API, the tunnel or the routing layer refuses to do."""

    def __init__(self, message, fault=None):
        super().__init__(message)
        self.fault = fault


# The fault names that mean "there is no session any more", whoever noticed:
# the daemon (NotLoggedIn, after a restart or the idle reaper), a backend with
# nothing logged in (NotLoggedIn too -- see not_logged_in), or Talk2M itself
# expiring the token (InvalidToken/SessionExpired). Every other refusal is
# about the thing that was asked for, not about the session asking.
SESSION_LOST = frozenset(("NotLoggedIn", "InvalidToken", "SessionExpired"))


def not_logged_in():
    """The error a backend raises when asked for something before a login.

    The same NotLoggedIn fault the daemon already sends for the same case, so a
    front end tells "the session is gone" apart from every other refusal by
    name, not by matching the English.
    """
    return Talk2MError("not logged in",
                       fault=Fault(None, "NotLoggedIn", "not logged in", "", ""))


# name -> (what happened, what to do about it)
FAULTS = {
    "InvalidClient": (
        "Talk2M rejected this client.",
        "Login must use Session.startAndGetInfoWithSecondStep; the legacy "
        "startAndGetInfo answers 1001 whatever you send it. See PROTOCOL.md.",
    ),
    "InvalidClientInterfaceVersion": (
        "Talk2M rejected this client's version.",
        "HMS has tightened the eCatcher revision header. Set CATCHFREE_REVISION to "
        "a current eCatcher version.",
    ),
    "InvalidCredentials": (
        "Incorrect account, user or password.",
        "All three have to match -- check the account name as well as the username.",
    ),
    "InvalidToken": ("Session expired, log in again.", ""),
    "SessionExpired": ("Session expired, log in again.", ""),
    "PasswordExpired": (
        "This Talk2M password has expired.",
        "Change it on the Talk2M portal, then log in again.",
    ),
    "MaximumNumberOfConnectedUserReached": (
        "Another session is already connected as this user.",
        "Talk2M allows one device per user. Disconnect the other session, or use "
        "a different Talk2M user.",
    ),
    "MaximumNumberOfConnectedDeviceReached": (
        "This device already has its maximum number of connected users.",
        "Someone else is on it. Wait, or ask them to disconnect.",
    ),
    "EwonOffline": (
        "The Ewon is offline.",
        "It has to be powered on and connected to Talk2M before you can reach it.",
    ),
    "DeviceNotOnline": (
        "The Ewon is offline.",
        "It has to be powered on and connected to Talk2M before you can reach it.",
    ),
    "ClientNotConnectedToVPN": (
        "Talk2M does not see our VPN tunnel.",
        "The tunnel came up locally but Talk2M has not registered it. Check that "
        "UDP 1194 outbound is not being dropped.",
    ),
    "MaxTraficReached": (  # HMS's spelling, kept so the name matches the wire
        "The account has used its traffic allowance.",
        "Check the account's consumption on the Talk2M portal.",
    ),
    "OutOfCredit": (
        "The account is out of credit.",
        "Top it up on the Talk2M portal.",
    ),
    "InternalError": ("Talk2M reported an internal error.", ""),
}

# Codes worth naming when faultString carries no class name.
CODE_NAMES = {
    1001: "InvalidClient",
    1004: "InvalidClientInterfaceVersion",
    1050: "InvalidCredentials",
    1051: "InvalidToken",
    1100: "InternalError",
}


def _class_name(fault_string):
    """The Java exception class name, if faultString actually carries one.

    Guarded: a bare capitalised word like "Incorrect Login" must not parse as a
    class, or every prose fault becomes a mystery type.
    """
    match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_.]*)", fault_string or "")
    if not match:
        return None
    token = match.group(1)
    if "." in token:
        return token.rsplit(".", 1)[-1]
    return token if token in FAULTS else None


def describe_fault(code, fault_string):
    """Translate an XML-RPC fault into something worth showing a person."""
    raw = fault_string or ""
    name = _class_name(raw) or CODE_NAMES.get(code)
    if name in FAULTS:
        message, hint = FAULTS[name]
        return Fault(code, name, message, hint, raw)
    detail = raw.strip() or "no detail"
    suffix = " (code %s)" % code if code is not None else ""
    return Fault(code, "Unknown", "Talk2M refused: %s%s" % (detail, suffix), "", raw)
