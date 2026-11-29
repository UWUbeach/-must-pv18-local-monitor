#!/usr/bin/env python3
"""Read-only MUST PV18 telemetry through an EyeBond WiFi dongle.

Dongle is redirected with:  set>server=<host>:8899;  (UDP 58899)
Protocol: 5E <id> 00 01 <len:2> FF 04 <Modbus RTU request/response>
Nothing is ever written to the inverter (FC03 reads only).
"""
import datetime
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TCP_PORT = 8899
HTTP_PORT = 8125
SLAVE = 4
ANNOUNCE_MSG = b"set>server=192.168.0.180:8899;"
ANNOUNCE_EVERY = 120
ADDRS = {
    "fast_a": (25205, 3),   # battery V, inverter V, grid V
    "fast_b": (25215, 2),   # load W, load %
    "fast_c": (25201, 1),   # WorkState (0..6)
    "fast_d": (113, 2),     # battery SoC %, SoH %
    "medium_a": (15205, 4),  # PV V, charger current, charger power
    "medium_b": (25213, 3),  # P inverter, P grid, P load
    "slow_a": (25225, 2),   # inverter Hz, grid Hz
    "slow_b": (20000, 1),   # model code
}
ENERGY_REGS = {
    "charger_energy_raw": 25245,     # AccumulatedChargerPower
    "discharger_energy_raw": 25247,  # AccumulatedDischargerPower
    "buy_energy_raw": 25249,         # AccumulatedBuyPower
    "sell_energy_raw": 25251,        # AccumulatedSellPower
    "load_energy_raw": 25253,        # AccumulatedLoadPower
    "solar_energy_raw": 15217,       # AccumulatedPower (charger)
}

STATE = {}
STATE_LOCK = threading.Lock()
LAST_DATA = 0.0


def crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFFFF


def mb_read(addr, count):
    p = bytes([SLAVE, 3, addr >> 8, addr & 0xFF, count >> 8, count & 0xFF])
    c = crc16(p)
    return p + bytes([c & 0xFF, c >> 8])


def timesync():
    n = datetime.datetime.now(datetime.timezone.utc)
    return bytes([0xFF, 1, n.year % 100, n.month, n.day,
                  n.hour, n.minute, n.second, 0, 0x23])


class Session:
    def __init__(self, sock):
        self.sock = sock
        self.sock.settimeout(0.5)
        self.buf = b""
        self.mid = 0x53
        self.lock = threading.Lock()

    def _send(self, payload):
        self.mid = (self.mid + 1) & 0xFF
        frame = bytes([0x5E, self.mid, 0, 1]) + len(payload).to_bytes(2, "big") + payload
        self.sock.sendall(frame)
        return self.mid

    def _frame(self, timeout):
        end = time.time() + timeout
        while time.time() < end:
            while self.buf and self.buf[0] != 0x5E:
                self.buf = self.buf[1:]
            if len(self.buf) >= 6:
                ln = int.from_bytes(self.buf[4:6], "big")
                if ln > 4096:
                    self.buf = self.buf[1:]
                    continue
                total = 6 + ln
                if len(self.buf) >= total:
                    f, self.buf = self.buf[:total], self.buf[total:]
                    return f[1], f[6:]
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            if not data:
                raise ConnectionError("dongle closed connection")
            self.buf += data
        return None

    def request(self, payload, timeout=2.0):
        with self.lock:
            mid = self._send(payload)
            end = time.time() + timeout
            while time.time() < end:
                got = self._frame(min(0.4, max(0.05, end - time.time())))
                if got and got[0] == mid:
                    return got[1]
            return None

    def read_regs(self, addr, count):
        raw = self.request(b"\xff\x04" + mb_read(addr, count))
        if not raw or raw[:2] != b"\xff\x04":
            return None
        p = raw[2:]
        if len(p) < 5 or p[0] != SLAVE or p[1] != 3:
            return None
        n = p[2]
        if n % 2 or len(p) < 3 + n + 2:
            return None
        body = p[:3 + n]
        if crc16(body) != int.from_bytes(p[3 + n:5 + n], "little"):
            return None
        return [int.from_bytes(body[3 + i * 2:5 + i * 2], "big")
                for i in range(n // 2)]

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def update(**values):
    global LAST_DATA
    with STATE_LOCK:
        STATE.update(values)
        LAST_DATA = time.time()


def poll_group(session, which, addr, count, keys, scale=1.0):
    vals = session.read_regs(addr, count)
    if vals is None:
        print("no reply from %s" % which, flush=True)
        return False
    if len(vals) < len(keys):
        print("short reply from %s: %s" % (which, vals), flush=True)
        return False
    update(**{k: round(v * scale, 2) for k, v in zip(keys, vals)})
    print("%s -> %s" % (which, vals), flush=True)
    return True


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        with STATE_LOCK:
            data = dict(STATE)
        data["age"] = round(time.time() - LAST_DATA, 1) if LAST_DATA else 9999
        data["online"] = data["age"] < 30
        data["ts"] = datetime.datetime.now().isoformat(timespec="seconds")
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def announce():
    """Re-point the dongle at us if it rebooted and went back to the cloud."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(1)
    for target in ("192.168.0.255", "192.168.0.46"):
        try:
            s.sendto(ANNOUNCE_MSG, (target, 58899))
        except OSError as exc:
            print("announce %s: %r" % (target, exc), flush=True)
    s.close()
    print("announced server=192.168.0.180:8899", flush=True)


def main():
    http = ThreadingHTTPServer(("127.0.0.1", HTTP_PORT), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    print("HTTP http://127.0.0.1:%d/state" % HTTP_PORT, flush=True)

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", TCP_PORT))
    srv.listen(2)
    srv.settimeout(1.0)
    print("Dongle listener on %d" % TCP_PORT, flush=True)

    session = None
    last_hb = 0.0
    last_announce = 0.0
    due = {"fast": 0.0, "medium": 0.0, "slow": 0.0}
    while True:
        if session is None:
            if time.time() - last_announce >= ANNOUNCE_EVERY:
                announce()
                last_announce = time.time()
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            session = Session(conn)
            print("Dongle connected: %s" % (addr,), flush=True)
            try:
                session.request(timesync(), 2.0)
            except Exception as exc:
                print("handshake: %r" % exc, flush=True)
            last_hb = time.time()
            due = {"fast": 0.0, "medium": 0.0, "slow": 0.0}
            continue

        now = time.time()
        try:
            if now - last_hb >= 25:
                session.request(timesync(), 1.5)
                last_hb = now

            if now >= due["fast"]:
                ok1 = poll_group(session, "25205", 25205, 3,
                                 ("battery_voltage", "inverter_voltage", "grid_voltage"), 0.1)
                ok2 = poll_group(session, "25215", 25215, 2,
                                 ("load_power", "load_percent"))
                ok3 = poll_group(session, "25201", 25201, 1, ("work_state",))
                ok4 = poll_group(session, "113", 113, 2,
                                 ("battery_soc", "battery_soh"))
                due["fast"] = time.time() + (3 if (ok1 or ok2 or ok3 or ok4) else 8)

            if now >= due["medium"]:
                poll_group(session, "15205", 15205, 4,
                           ("pv_voltage", "battery_voltage_charger",
                            "charge_current", "charge_power"),
                           0.1)
                poll_group(session, "25213", 25213, 3,
                           ("p_inverter", "p_grid", "p_load"))
                due["medium"] = time.time() + 10

            if now >= due["slow"]:
                poll_group(session, "25225", 25225, 2,
                           ("inverter_frequency", "grid_frequency"), 0.01)
                poll_group(session, "20000", 20000, 1, ("model_code",))
                for key, addr in ENERGY_REGS.items():
                    vals = session.read_regs(addr, 2)
                    if vals is not None and len(vals) >= 2:
                        # MUST stores kWh as high word * 1000 + low word * 0.1
                        kwh = round(vals[0] * 1000 + vals[1] * 0.1, 1)
                        update(**{key.replace("_raw", ""): kwh})
                        print("%s (%d) -> %.1f kWh  raw=%s" %
                              (key, addr, kwh, vals), flush=True)
                due["slow"] = time.time() + 60

            if now - LAST_DATA > 120:
                print("no data too long, reconnecting", flush=True)
                raise ConnectionError("stale")
        except Exception as exc:
            print("session error: %r" % exc, flush=True)
            session.close()
            session = None
            time.sleep(3)
            continue
        time.sleep(0.2)


if __name__ == "__main__":
    main()
