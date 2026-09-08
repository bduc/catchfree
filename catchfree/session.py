"""The connect sequence, as a state machine that narrates itself.

PROTOCOL.md section 3 is the specification. Everything that touches the
network or the route table is injectable, so the sequence can be tested
without root, openvpn or Talk2M.
"""

import ipaddress
import os
import shutil
import sys
import tempfile
import threading
import time
from typing import NamedTuple

from . import vpn
from .errors import Talk2MError
from .protocol import STATUS_ONLINE


class State:
    IDLE = "idle"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTING = "disconnecting"


STEPS = ("endpoint", "tunnel", "registered", "device", "route")


class Event(NamedTuple):
    step: str        # one of STEPS, or "log"
    status: str      # "start", "ok", "fail"
    message: str
    detail: str = ""


RUNTIME_DIR = "/run/catchfree"


def _default_workdir():
    """Where the session's certificates and ovpn config live.

    Prefer the daemon's RuntimeDirectory: systemd creates and removes it, so a
    crash cannot leave the private key behind. Under `sudo catchfree connect`
    there is no daemon and no such directory, so fall back to /run, and to the
    system temp dir on a host without it.
    """
    for base in (RUNTIME_DIR, "/run"):
        if os.path.isdir(base) and os.access(base, os.W_OK):
            return _make_workdir(base)
    return _make_workdir(None)


def _make_workdir(base):
    workdir = tempfile.mkdtemp(prefix="catchfree-", dir=base)
    os.chmod(workdir, 0o700)
    return workdir


def _default_cleanup(workdir):
    for name in ("ca.crt", "client.crt", "client.key", "catchfree.ovpn"):
        try:
            os.unlink(os.path.join(workdir, name))
        except OSError:
            pass
    shutil.rmtree(workdir, ignore_errors=True)


class ConnectSession:
    """One user tunnel and at most one connected device.

    Talk2M allows a user one device at a time, so this holds a single
    connection. Several sessions need several Talk2M users.
    """

    def __init__(self, api, on_event=None, tunnel_starter=None, route_applier=None,
                 local_nets=None, workdir_factory=None, openvpn_binary=None,
                 cert_writer=None, cleanup=None, poll_interval=0.25, poll_timeout=60):
        self.api = api
        self.state = State.IDLE
        self._on_event = on_event or (lambda event: None)
        self._start_tunnel = tunnel_starter or vpn.start_openvpn
        self._route = route_applier or vpn.route
        self._local_nets = local_nets
        self._workdir_factory = workdir_factory or _default_workdir
        self._openvpn_binary = openvpn_binary
        self._write_certs = cert_writer or vpn.write_session_files
        self._cleanup = cleanup or _default_cleanup
        self._poll_interval = poll_interval
        self._poll_timeout = poll_timeout

        self._device = None
        self._tunnel = None
        self._workdir = None
        self._gateway = None
        self._routes = []
        self._route_mode = "none"
        self._conflict = None
        self._connected_device_id = None
        self._tunnel_registered = False
        self._since = None
        # Teardown can be entered from the caller's thread (disconnect) or from
        # the log pump (openvpn died). Reentrant, because _connect's failure
        # path tears down while already holding it.
        self._lock = threading.RLock()
        self._pump = None
        self._snapshot = {}
        self._publish()

    # -- events

    def _emit(self, step, status, message, detail=""):
        try:
            self._on_event(Event(step, status, message, detail))
        except Exception as exc:
            # A listener that raises must not kill the pump thread: nothing would
            # drain openvpn's stdout after that, which is the freeze the pump
            # exists to prevent.
            print("warning: event listener failed: %s" % exc, file=sys.stderr)

    # -- public

    def _publish(self):
        """Refresh the snapshot status() serves. Call with the lock held."""
        tunnel = self._tunnel
        self._snapshot = {
            "state": self.state,
            "device": dict(self._device) if self._device else None,
            "gateway": self._gateway,
            "ifname": tunnel.ifname if tunnel else None,
            "vpnIp": tunnel.vpn_ip if tunnel else None,
            "routes": [str(net) for net in self._routes],
            "routeMode": self._route_mode,
            "conflict": str(self._conflict) if self._conflict else None,
            "since": self._since,
        }

    def status(self):
        """A snapshot, readable from any thread without blocking.

        Deliberately does not take the lock: connect() holds it for the whole
        sequence, which can be a minute of polling, and a front-end that blocks
        that long on a status poll is worse than one reading a value a few
        milliseconds stale. Rebinding self._snapshot is atomic.
        """
        return dict(self._snapshot)

    def connect(self, device_id):
        with self._lock:
            if self.state != State.IDLE:
                raise Talk2MError("already connected to %s"
                                  % (self._device or {}).get("name"))
            self.state = State.CONNECTING
            self._publish()
            try:
                return self._connect(device_id)
            except BaseException:
                # BaseException, not Exception: a KeyboardInterrupt or SystemExit
                # mid-sequence must not skip teardown either -- state stuck at
                # CONNECTING, openvpn still running and the private key still on
                # disk is exactly the failure mode this class exists to avoid.
                self._teardown_to_idle()
                raise

    def disconnect(self):
        with self._lock:
            if self.state == State.IDLE:
                return
            self.state = State.DISCONNECTING
            self._publish()
            self._teardown_to_idle()

    # -- the sequence

    def _connect(self, device_id):
        device = self.api.find_device(device_id)
        self._device = device
        self._publish()   # name the device now: the tunnel step below can take a minute

        self._emit("endpoint", "start", "Choosing a VPN endpoint")
        endpoint_info = self.api.vpn_endpoints(device["id"])
        endpoint = vpn.pick_endpoint(endpoint_info)
        proto = "udp" if endpoint["protocol"] == 0 else "tcp"
        self._emit("endpoint", "ok", "%s:%s/%s" % (
            endpoint["hostname"] or endpoint["ip"], endpoint["port"], proto),
            endpoint_info.get("name") or "")

        self._emit("tunnel", "start", "Bringing the tunnel up")
        binary = self._openvpn_binary or vpn.find_openvpn()
        cert = (self.api.startup or {}).get("userCertificate") or self.api.certificate()
        self._workdir = self._workdir_factory()
        self._write_certs(self._workdir, cert, endpoint, binary)
        self._tunnel = self._start_tunnel(
            binary, self._workdir,
            lambda line: self._emit("log", "ok", line),
        )
        self._emit("tunnel", "ok", "%s = %s" % (self._tunnel.ifname, self._tunnel.vpn_ip))
        self._publish()

        self._emit("registered", "start", "Waiting for Talk2M to see the tunnel")
        self._wait_until_registered()
        self._tunnel_registered = True
        self._emit("registered", "ok", "Talk2M sees the tunnel")

        self._emit("device", "start", "Connecting %s" % device["name"])
        # Recorded BEFORE the call, not after. connect_device is a network
        # round trip to Talk2M, and the moment it reaches the server the Ewon
        # is connected -- whatever happens to us afterwards. Setting this on
        # the way out meant that a Ctrl-C, an exception, or a timeout on a
        # call the server actually honoured left the device connected at
        # Talk2M with nothing here tracking it: teardown skipped
        # disconnect_device, and the next person to try that site was told
        # somebody else had it. Nothing in catchfree could clear it; it took
        # eCatcher, or the far end dropping.
        #
        # This covers the cases where the process lives long enough to run
        # teardown, which is all of them above. A SIGKILL or a machine losing
        # power still strands the device -- the id is in memory, and nothing
        # here outlives that. Fixing THAT means asking Talk2M who it thinks is
        # connected at startup, which is a different change.
        #
        # The cost of recording it early is a disconnect_device for a device
        # that was never connected. Where that is knowable it is undone below;
        # where it is not, the pointless call stands. Talk2M refuses it
        # harmlessly and teardown already swallows the refusal -- see
        # _teardown. An unnecessary call is a much smaller thing than an
        # abandoned tunnel on someone's machine.
        self._connected_device_id = device["id"]
        try:
            info = self.api.connect_device(device["id"])
        except Talk2MError as exc:
            # A fault means Talk2M itself answered, and the answer was no --
            # offline, in use, not permitted. The device is definitely not
            # connected, so take the id back and let teardown skip a call that
            # would only be refused again.
            #
            # No fault means nobody answered: a reset socket, a timeout, a
            # proxy in the middle. From here "refused" and "succeeded, reply
            # lost" are the same event, and only one of the two is safe to
            # assume. Keep the id.
            if exc.fault is not None:
                self._connected_device_id = None
            raise
        self._gateway = info["vpnIp"]
        self._emit("device", "ok", "%s is at %s" % (device["name"], self._gateway))
        self._publish()

        self._apply_routes(device)
        self._publish()

        self._since = time.time()
        self.state = State.CONNECTED
        self._publish()
        self._start_pump()
        return self.status()

    def _start_pump(self):
        """Drain openvpn's output for the life of the tunnel.

        Two jobs: turn log lines into events, and notice when openvpn exits.
        Without this nothing reads the pipe after startup, and openvpn blocks
        once the buffer fills -- which on a long tunnel looks like a freeze.
        """
        tunnel = self._tunnel

        def pump():
            while True:
                line = tunnel.read_line()
                if not line:
                    break
                self._emit("log", "ok", line.rstrip())
            self._on_tunnel_exit(tunnel)

        self._pump = threading.Thread(target=pump, name="catchfree-openvpn", daemon=True)
        self._pump.start()

    def _on_tunnel_exit(self, tunnel):
        with self._lock:
            if self._tunnel is not tunnel or self.state != State.CONNECTED:
                return  # we are already tearing this down on purpose
            self._emit("tunnel", "fail", "openvpn exited (rc=%s)" % tunnel.poll())
            self.state = State.DISCONNECTING
            self._publish()
            self._teardown_to_idle()

    def _wait_until_registered(self):
        deadline = time.time() + self._poll_timeout
        while time.time() < deadline:
            # Check for a dead tunnel first. Talk2M's status lags reality, so it can
            # still report online for a few seconds after openvpn exits. If we checked
            # the online status first, we could succeed and proceed to connectDevice
            # (which acts on real hardware) with no tunnel running.
            tunnel = self._tunnel
            rc = tunnel.poll() if tunnel is not None else None
            if rc is not None:
                self._emit("registered", "fail",
                           "openvpn exited (rc=%s) before Talk2M saw the tunnel" % rc)
                raise Talk2MError(
                    "openvpn exited (rc=%s) before Talk2M saw the tunnel" % rc)
            if self.api.user_connection().get("connectionStatus") == STATUS_ONLINE:
                return
            time.sleep(self._poll_interval)
        self._emit("registered", "fail", "Talk2M never reported our tunnel as online")
        raise Talk2MError(
            "Talk2M never reported our user tunnel as online. The tunnel is up "
            "locally but Talk2M has not registered it."
        )

    def _apply_routes(self, device):
        lan_ip, mask = device.get("lanIp"), device.get("subnetMask")
        if not (lan_ip and mask):
            self._route_mode = "none"
            self._emit("route", "ok",
                       "No LAN configured on the device; only %s is reachable" % self._gateway)
            return

        self._emit("route", "start", "Routing the machine LAN")
        lan_net = ipaddress.IPv4Network("%s/%s" % (lan_ip, mask), strict=False)
        local_nets = self._local_nets if self._local_nets is not None else vpn.local_networks()
        plan = vpn.plan_routes(lan_net, lan_ip, local_nets, self._lan_device_ips(device))
        for net in plan.nets:
            self._route("add", net, self._gateway, self._tunnel.ifname)
            self._routes.append(net)
        self._route_mode = plan.mode
        self._conflict = plan.conflict
        if plan.mode == "hosts":
            self._emit("route", "ok",
                       "%s overlaps a network you are already on; routed %d host(s) instead"
                       % (lan_net, len(plan.nets)),
                       ", ".join(str(net) for net in plan.nets))
        else:
            self._emit("route", "ok", "%s via %s" % (lan_net, self._gateway))

    @staticmethod
    def _lan_device_ips(device):
        """Known hosts behind the Ewon, when the caller has attached them.

        Filled from Device.getLanDeviceInfos by whoever built the device dict;
        absent is fine, it just means the host-route fallback reaches the Ewon
        only.
        """
        return [d.get("ip") for d in (device.get("lanDevices") or []) if d.get("ip")]

    # -- teardown, in the order PROTOCOL.md section 3 step 8 gives

    def _teardown_to_idle(self):
        """Tear down and land in IDLE whatever happens on the way."""
        try:
            self._teardown()
        finally:
            self.state = State.IDLE
            self._publish()

    def _teardown(self):
        for net in self._routes:
            try:
                self._route("del", net, self._gateway, self._tunnel.ifname if self._tunnel else None)
            except Exception as exc:
                self._emit("route", "fail", "could not remove route %s: %s" % (net, exc))
        self._routes = []

        if self._connected_device_id is not None:
            device_id, self._connected_device_id = self._connected_device_id, None
            try:
                self.api.disconnect_device(device_id)
            except Exception as exc:
                self._emit("device", "fail", "teardown warning: %s" % exc)

        if self._tunnel_registered:
            # Tracked separately from _connected_device_id: _wait_until_registered
            # succeeding means Talk2M already has our user tunnel even if
            # connectDevice never did (an offline Ewon, say), and PROTOCOL.md
            # section 3 step 8 lists closeUserTunnel as its own call.
            self._tunnel_registered = False
            try:
                self.api.close_user_tunnel()
            except Exception as exc:
                self._emit("device", "fail", "teardown warning: %s" % exc)

        if self._tunnel is not None:
            try:
                self._tunnel.stop()
            except Exception as exc:
                self._emit("tunnel", "fail", "could not stop openvpn: %s" % exc)
            finally:
                self._tunnel = None
        # Deliberately not joined: the pump may be blocked in read_line() and is
        # about to see EOF, and joining while holding the lock it needs would
        # deadlock. It exits on its own, and finds _tunnel already None.
        self._pump = None

        if self._workdir is not None:
            try:
                self._cleanup(self._workdir)
            except Exception as exc:
                self._emit("tunnel", "fail",
                           "could not remove %s: %s" % (self._workdir, exc))
            self._workdir = None

        self._device = None
        self._gateway = None
        self._route_mode = "none"
        self._conflict = None
        self._since = None
