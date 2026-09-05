"""Connection statistics.

The kernel already counts every byte crossing the tap interface, so the numbers
come from /sys/class/net rather than from openvpn's management interface: no
extra openvpn flags, no second control channel, nothing to keep in sync. Rates
are differenced between samples, which means the first sample of a connection
has totals but no rate -- reporting 0 B/s there would be a lie.
"""

import os
import re
import subprocess
import time

COUNTERS = (
    ("rxBytes", "rx_bytes"),
    ("txBytes", "tx_bytes"),
    ("rxPackets", "rx_packets"),
    ("txPackets", "tx_packets"),
    ("rxDropped", "rx_dropped"),
    ("txDropped", "tx_dropped"),
)

STATS_KEYS = ("ifname", "rxBytes", "txBytes", "rxPackets", "txPackets",
              "rxDropped", "txDropped", "rxRate", "txRate", "rtt", "loss")

SYS_NET = "/sys/class/net"


def idle_stats():
    """What every backend reports when there is no tunnel.

    Same keys in every state, for the same reason idle_status() has them: the
    front-end renders one template and never asks which case it is in.
    """
    return {key: None for key in STATS_KEYS}


def read_counters(ifname, root=SYS_NET):
    """-> the six counters as ints, or None if the interface is not there."""
    if not ifname:
        return None
    base = os.path.join(root, ifname, "statistics")
    if not os.path.isdir(base):
        return None
    got = {}
    any_read = False
    for key, filename in COUNTERS:
        try:
            with open(os.path.join(base, filename)) as handle:
                got[key] = int(handle.read().strip())
            any_read = True
        except (IOError, OSError, ValueError):
            # Drivers vary in which counters they expose. One missing file must
            # not cost us the others.
            got[key] = 0
    if not any_read:
        # Not one counter could be read: the interface vanished between the
        # isdir check and these opens (the daemon tears the tap device down
        # while a poll is mid-read), not a live interface pushing zero
        # traffic. An all-zero dict here would be indistinguishable from
        # that -- and a lie.
        return None
    return got


class Sampler(object):
    """Turns successive counter reads into rates.

    Holds one baseline. Anything that invalidates it -- a different interface, a
    counter that went backwards because tap0 was recreated, no elapsed time --
    drops the rate for that sample rather than reporting a made-up number.
    """

    def __init__(self, clock=time.time):
        self._clock = clock
        self._last = None       # (ifname, when, counters)

    def reset(self):
        self._last = None

    def sample(self, ifname, root=SYS_NET):
        counters = read_counters(ifname, root=root)
        if counters is None:
            self._last = None
            return idle_stats()

        now = self._clock()
        result = idle_stats()
        result["ifname"] = ifname
        result.update(counters)

        last = self._last
        if last is not None and last[0] == ifname:
            elapsed = now - last[1]
            if elapsed > 0:
                for key in ("rxBytes", "txBytes"):
                    delta = counters[key] - last[2][key]
                    if delta >= 0:
                        result[key[:2] + "Rate"] = delta / elapsed

        self._last = (ifname, now, counters)
        return result


PING_RE = re.compile(
    r"(?:^|\s)(\d+)% packet loss"                     # loss
    r"|rtt [^=]*= [\d.]+/([\d.]+)/"                   # avg rtt (iputils)
)


def parse_ping(output):
    """-> (rtt_ms or None, loss_percent or None) from `ping` output."""
    rtt = None
    loss = None
    for match in PING_RE.finditer(output):
        if match.group(1) is not None:
            loss = float(match.group(1))
        if match.group(2) is not None:
            rtt = float(match.group(2))
    return rtt, loss


def probe_rtt(address, count=1, timeout=1, runner=None):
    """Round-trip time to the Ewon, in ms. None when it cannot be measured.

    Latency is the number that tells an engineer whether a site is on fibre or
    on a congested 4G modem, so it is worth a subprocess. Bounded hard: one
    echo, one second, never blocking the caller for longer.
    """
    if not address:
        return None, None
    argv = ["ping", "-n", "-c", str(count), "-W", str(timeout), address]
    run = runner or _run_ping
    try:
        output = run(argv, timeout + count + 2)
    except Exception:
        return None, None
    if output is None:
        return None, None
    return parse_ping(output)


def _run_ping(argv, timeout, popen=subprocess.Popen):
    # PING_RE expects a '.' decimal separator. Under a locale that uses a
    # comma (French, plausible on the primary user's Belgian system), the
    # rtt would silently fail to parse. Pin LC_ALL on a copy of the real
    # environment -- a bare dict would strip PATH and break the exec.
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        proc = popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                     env=env)
    except (IOError, OSError):
        return None
    try:
        out, _ = proc.communicate(timeout=timeout)
    except Exception:
        proc.kill()
        proc.communicate()
        return None
    return out.decode("utf-8", "replace")
