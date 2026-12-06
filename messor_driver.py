import logging
import re
import socket
import struct
import threading
import time
from datetime import datetime

import numpy as np

from daq_base import DAQDriver

# ============================================================================
# Messor DAQ driver for the FTS application.
#
# Talks to the Messor DAQ board (STM32H723 firmware, messor_daq_fw) over its
# binary "MEAS" protocol v2, either on USB CDC-ACM (VID:PID CAFE:4010) or on
# TCP port 5000. Wire format (little-endian everywhere):
#     "MEAS" (4) | cmd u8 | rsv[3] | payload      (8 B header)
# Protocol contract: messor_daq_fw/tasks/host_proto.h (read it, do not
# re-derive); reference host client: messor_daq_fw/agent_tooling/stream_test/
# meas_link.py and MessorScripts/messor_test.py.
#
# Channel mapping for FTIR: channel A -> lastReferenceData (HeNe reference
# interferogram), channel B -> lastInterferogramData (primary detector).
# The app derives the OPD axis from the reference fringes, so the actual
# sample rate only needs to cover the scan duration, not match the MFLI table.
#
# TRIGGER NOTE: the Messor firmware has NO analog level/threshold trigger.
# triggerLevel / triggerReference / triggerHysteresis are accepted but
# ignored. With triggerEnabled the driver arms on the external TRG_IN BNC
# edge (TRIG_CFG in_edge=1); if no edge arrives before half the acquisition
# deadline, the arm is cancelled and the driver falls back to a software
# trigger, so a measurement still completes instead of failing 100%.
# ============================================================================

# ---- protocol constants (tasks/host_proto.h) -------------------------------
MAGIC = b"MEAS"
HDR_LEN = 8

CMD_GET_INFO = 0x00
CMD_GET_STATUS = 0x01
CMD_REQUEST = 0x02
CMD_GET_CAPTURE = 0x03
CMD_GET_NETINFO = 0x04
CMD_ACQ_CTL = 0x07
CMD_TRIG_CFG = 0x08
CMD_TRIG_STATUS = 0x09
CMD_EVENT = 0x7F

SUB_CONFIGURE = 0
SUB_TRIGGER = 1

STATUS_WORDS = 18
STATUS_KEYS = ("task_state", "cfg_busy", "cfg_status", "cfg_fs", "cfg_hpf",
               "cfg_rolloff", "cfg_delay", "cfg_preamp", "capture_state",
               "capture_status", "frames_req", "frames_done", "capture_seq",
               "cfg_seq", "adc_seq_state", "ovf_hi_count", "frame_mode",
               "ch_mode")
ST_CAPTURE_STATE = 8
ST_CAPTURE_STATUS = 9
ST_FRAMES_REQ = 10
ST_FRAMES_DONE = 11
ST_CAPTURE_SEQ = 12
ST_CFG_BUSY = 1
ST_CFG_STATUS = 2
ST_CFG_SEQ = 13
ST_FRAME_MODE = 16

CAP_IDLE, CAP_ARMING, CAP_RUNNING, CAP_DONE, CAP_OVERFLOW, CAP_ERROR = range(6)

FRAME_MODE_STD = 0       # 24-bit MSB-justified in a 32-bit word: code = word >> 8
FRAME_MODE_HEX16 = 1     # 16-bit right-aligned (768 kHz): code = (int16)(word & 0xFFFF)

NODE_FRAMES = 1024       # capture chunk grid: pieces are node-aligned
FRAME_BYTES = 16         # 4 channels x 4 B per frame

REPLY_LEN = {
    CMD_GET_INFO: 16,
    CMD_GET_STATUS: STATUS_WORDS * 4,
    CMD_REQUEST: STATUS_WORDS * 4,
    CMD_GET_NETINFO: 20,
    CMD_ACQ_CTL: 8,
    CMD_TRIG_CFG: 8,
    CMD_TRIG_STATUS: 48,
}
ACCEPT_CMDS = frozenset(REPLY_LEN) | {CMD_GET_CAPTURE, CMD_EVENT}

# AK5554 fs enum (adc_fs_t): 0..4 = 48/96/192/384/768 kHz. 768 kHz is HEX16 and
# excluded from v1 of this driver (see MESSOR_FS_HZ below).
FS_ENUM_HZ = (48000, 96000, 192000, 384000, 768000)

# ---- analog scaling (firmware_guide.md section 5.2) ------------------------
ADC_VFS_V = 2.8          # differential full-scale at the ADC, volts
FS_CODE_24 = 8388607.0   # full-scale positive 24-bit code
PREAMP_GAIN_X1 = 1.0     # preamp_mask = 0 -> x1 (the only mode this driver uses)

MESSOR_USB_VID = 0xCAFE
MESSOR_USB_PID = 0x4010
DEFAULT_SERIAL_PORT = "/dev/serial/by-id/usb-Messor_Messor_DAQ_CDC_0001-if00"
TCP_PORT = 5000


def _build_crc_table():
    table = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if (c & 0x80000000) else (c << 1) & 0xFFFFFFFF
        table.append(c)
    return table


_CRC_TABLE = _build_crc_table()


def crc32_mpeg2(data: bytes) -> int:
    """CRC-32/MPEG-2 of a byte stream (poly 0x04C11DB7, init 0xFFFFFFFF, no
    reflection, no final XOR). Check: crc32_mpeg2(b"123456789") == 0x0376E6E7."""
    crc = 0xFFFFFFFF
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) ^ b) & 0xFF]
    return crc


def crc32_mpeg2_payload(data: bytes) -> int:
    """The CRC the device ships in a source-1 GET_CAPTURE trailer for `data`.

    The device's CRC unit consumes each 32-bit word MSB-first, so a
    little-endian payload word 0xAABBCCDD contributes AA BB CC DD: the host
    must byte-reverse every 4-byte group before the MSB-first CRC
    (host_proto.h SOURCE section, verified on hardware 2026-12-05)."""
    n = len(data) - (len(data) % 4)
    if n:
        rev = np.frombuffer(data[:n], dtype=np.uint8).reshape(-1, 4)[:, ::-1].reshape(-1).tobytes()
    else:
        rev = b""
    return crc32_mpeg2(rev)


def capture_pieces(start: int, n: int):
    """Piece sizes in frames, per plane, of a GET_CAPTURE span (chunk grid)."""
    if n <= 0:
        return []
    b0 = (NODE_FRAMES - (start % NODE_FRAMES)) % NODE_FRAMES
    out = []
    rem = n
    if b0 > 0:
        take = min(b0, rem)
        out.append(take)
        rem -= take
    while rem > 0:
        take = min(NODE_FRAMES, rem)
        out.append(take)
        rem -= take
    return out


class ProtoError(RuntimeError):
    pass


# ---- transports -------------------------------------------------------------
class SerialTransport:
    def __init__(self, port: str):
        import serial  # local import keeps the module importable without it
        # write_timeout is mandatory: pyserial blocks forever in write() when
        # the device stops draining the CDC OUT endpoint. pyserial asserts DTR
        # on open, which the board's LED policy reads as "host app connected".
        self._s = serial.Serial(port, 115200, timeout=0.05, write_timeout=5.0)
        self.port = port
        self._s.reset_input_buffer()
        self._s.reset_output_buffer()

    def write(self, data: bytes) -> None:
        try:
            self._s.write(data)
            self._s.flush()
        except Exception as exc:
            raise ProtoError(f"TX stalled on {self._s.port}: {exc}") from exc

    def read(self, n: int, timeout: float) -> bytes:
        self._s.timeout = max(0.0, timeout)
        return self._s.read(n)

    def drain(self, quiet: float = 0.12, limit: float = 2.0) -> None:
        self._s.timeout = quiet
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < limit:
            if not self._s.read(4096):
                break

    def close(self) -> None:
        try:
            self._s.close()
        except Exception:
            pass


class TcpTransport:
    def __init__(self, host: str, port: int = TCP_PORT):
        self._sock = socket.create_connection((host, port), timeout=5.0)
        self.host = host
        self.port = port

    def write(self, data: bytes) -> None:
        try:
            self._sock.settimeout(5.0)
            self._sock.sendall(data)
        except Exception as exc:
            raise ProtoError(f"TX stalled on {self.host}:{self.port}: {exc}") from exc

    def read(self, n: int, timeout: float) -> bytes:
        deadline = time.perf_counter() + max(0.0, timeout)
        out = bytearray()
        while len(out) < n:
            remain = deadline - time.perf_counter()
            if remain <= 0:
                break
            try:
                self._sock.settimeout(remain)
                chunk = self._sock.recv(min(65536, n - len(out)))
            except socket.timeout:
                break
            except Exception as exc:
                raise ProtoError(f"RX failed on {self.host}:{self.port}: {exc}") from exc
            if not chunk:
                break
            out += chunk
        return bytes(out)

    def drain(self, quiet: float = 0.12, limit: float = 2.0) -> None:
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < limit:
            if not self.read(4096, quiet):
                break

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass


# ---- frame reader: hunts the magic past interleaved console log lines -------
class FrameReader:
    def __init__(self, transport):
        self._t = transport
        self._buf = bytearray()
        self._off = 0
        self.noise_bytes = 0

    def _compact(self):
        if self._off >= 4096:
            del self._buf[:self._off]
            self._off = 0

    def avail(self) -> int:
        return len(self._buf) - self._off

    def need(self, n: int, deadline: float) -> bool:
        while self.avail() < n:
            remain = deadline - time.perf_counter()
            if remain <= 0:
                return False
            data = self._t.read(max(1, min(n - self.avail(), 1 << 20)), remain)
            if data:
                self._buf += data
            elif time.perf_counter() >= deadline:
                return False
        return True

    def next_header(self, timeout: float, accept=ACCEPT_CMDS):
        """(cmd, rsv3) of the next acceptable frame header, or None on timeout.

        Anything that is not an acceptable header (ASCII console echo, stray
        bytes) is skipped one byte at a time."""
        deadline = time.perf_counter() + max(0.0, timeout)
        while True:
            idx = self._buf.find(MAGIC, self._off)
            if idx < 0:
                keep_from = len(self._buf) - 3  # a split magic may straddle reads
                if keep_from > self._off:
                    self.noise_bytes += keep_from - self._off
                    self._off = keep_from
                    self._compact()
                if not self.need(max(4, self.avail() + 1), deadline):
                    return None
                continue
            if idx > self._off:
                self.noise_bytes += idx - self._off
                self._off = idx
            if self.avail() < HDR_LEN:
                if not self.need(HDR_LEN, deadline):
                    return None
                continue
            cmd = self._buf[self._off + 4]
            if cmd not in accept:
                self._off += 1  # false magic inside noise/payload: skip one byte
                continue
            rsv = bytes(self._buf[self._off + 5:self._off + 8])
            self._off += HDR_LEN
            self._compact()
            return cmd, rsv

    def take(self, n: int, deadline: float):
        """n bytes from the buffer, or None on timeout."""
        if n <= 0:
            return b""
        if not self.need(n, deadline):
            return None
        out = bytes(self._buf[self._off:self._off + n])
        self._off += n
        self._compact()
        return out


# ---- slim MEAS v2 client ----------------------------------------------------
class MeasClient:
    def __init__(self, transport):
        self._t = transport
        self.r = FrameReader(transport)

    def _send(self, cmd: int, payload: bytes = b"", rsv0: int = 0) -> None:
        hdr = MAGIC + bytes((cmd & 0xFF, rsv0 & 0xFF, 0, 0))
        self._t.write(hdr + payload)

    def _reply(self, cmd: int, payload: bytes, n: int, timeout: float,
               rsv0: int = 0) -> bytes:
        """Send a request, return its n-byte payload; skip stale/other frames."""
        self._send(cmd, payload, rsv0)
        deadline = time.perf_counter() + max(0.0, timeout)
        while True:
            remain = deadline - time.perf_counter()
            if remain <= 0:
                raise ProtoError(f"no reply to cmd 0x{cmd:02x} within {timeout:.1f} s")
            hdr = self.r.next_header(remain)
            if hdr is None:
                raise ProtoError(f"no reply to cmd 0x{cmd:02x} within {timeout:.1f} s")
            got, rsv = hdr
            if got == cmd:
                body = self.r.take(n, deadline)
                if body is None:
                    raise ProtoError(f"reply 0x{cmd:02x} payload truncated")
                return body
            if got == CMD_EVENT:
                self.r.take(8, min(deadline, time.perf_counter() + 0.2))
                continue
            known = REPLY_LEN.get(got)
            if known:
                self.r.take(known, min(deadline, time.perf_counter() + 0.05))
            # stale reply / echo of a swallowed frame: drop and keep waiting

    def get_info(self, timeout: float = 3.0) -> dict:
        w = struct.unpack("<4I", self._reply(CMD_GET_INFO, b"", 16, timeout))
        return {"proto_version": w[0] & 0xFFFF, "capture_max_frames": w[1],
                "lrck_hz": w[2], "fs_meas_hz": w[3]}

    def get_status(self, timeout: float = 3.0) -> dict:
        w = struct.unpack(f"<{STATUS_WORDS}I",
                          self._reply(CMD_GET_STATUS, b"", STATUS_WORDS * 4, timeout))
        return dict(zip(STATUS_KEYS, w))

    @staticmethod
    def _request_payload(sub: int, fs_enum: int, frames: int,
                         hpf: int = 0, rolloff: int = 0, delay: int = 0,
                         preamp_mask: int = 0, ch_mode: int = 0) -> bytes:
        # host_proto.h 0x02: [0]sub [1]fs [2]hpf [3]rolloff [4]delay
        # [5]preamp_mask [6]rsv [7]ch_mode [8:12]frames u32 LE
        return struct.pack("<BBBBBBBBI", sub, fs_enum & 0xFF, hpf & 1,
                           rolloff & 1, delay & 1, preamp_mask & 0xFF, 0,
                           ch_mode & 0xFF, frames & 0xFFFFFFFF)

    def configure(self, fs_enum: int, timeout: float = 10.0) -> dict:
        return self._status_reply(CMD_REQUEST, self._request_payload(SUB_CONFIGURE, fs_enum, 0), timeout)

    def trigger(self, frames: int, timeout: float = 10.0) -> dict:
        return self._status_reply(CMD_REQUEST, self._request_payload(SUB_TRIGGER, 0, frames), timeout)

    def _status_reply(self, cmd: int, payload: bytes, timeout: float) -> dict:
        w = struct.unpack(f"<{STATUS_WORDS}I", self._reply(cmd, payload, STATUS_WORDS * 4, timeout))
        return dict(zip(STATUS_KEYS, w))

    def acq_ctl(self, op: int, timeout: float = 12.0) -> dict:
        w = struct.unpack("<2I", self._reply(CMD_ACQ_CTL, bytes((op & 0xFF,)), 8, timeout))
        return {"status": w[0], "acq_state": w[1]}

    def trig_cfg(self, in_edge: int = 0, out_mode: int = 0, timeout: float = 3.0) -> dict:
        body = self._reply(CMD_TRIG_CFG, struct.pack("<BB6x", in_edge & 0xFF, out_mode & 0xFF), 8, timeout)
        status, packed = struct.unpack("<2I", body)
        return {"status": status, "in_edge": packed & 0xFF,
                "out_mode": (packed >> 8) & 0xFF, "armed": (packed >> 16) & 0xFF}

    def get_capture_crc(self, start: int, n: int, first_byte_timeout: float = 10.0,
                        body_timeout: float = 60.0):
        """GET_CAPTURE source 1 (ring + per-chunk CRC32 trailers).

        Returns (clean_payload, crc_bad, crc_checked), or None for an EMPTY
        reply (unservable range / not DONE). clean_payload is the block-major
        raw stream: plane 0 (A/B word pairs) then plane 1 (C/D), n*16 B total."""
        pieces = capture_pieces(start, n)
        self._send(CMD_GET_CAPTURE, struct.pack("<II", start & 0xFFFFFFFF, n & 0xFFFFFFFF), rsv0=1)
        deadline = time.perf_counter() + first_byte_timeout
        while True:
            hdr = self.r.next_header(deadline - time.perf_counter())
            if hdr is None:
                raise ProtoError("no GET_CAPTURE reply header")
            got, rsv = hdr
            if got == CMD_GET_CAPTURE:
                break
            if got == CMD_EVENT:
                self.r.take(8, min(deadline, time.perf_counter() + 0.2))
                continue
            known = REPLY_LEN.get(got)
            if known:
                self.r.take(known, min(deadline, time.perf_counter() + 0.05))
        # an unservable request answers header-only: probe briefly for payload
        if not self.r.need(1, time.perf_counter() + 0.5):
            return None
        blobs = [bytearray(), bytearray()]
        crc_bad = crc_checked = 0
        body_deadline = time.perf_counter() + body_timeout
        for plane in (0, 1):
            for nf in pieces:
                nb = nf * 8
                pay = self.r.take(nb, body_deadline)
                if pay is None:
                    raise ProtoError("GET_CAPTURE body truncated")
                tr = self.r.take(4, body_deadline)
                if tr is None:
                    raise ProtoError("GET_CAPTURE CRC trailer truncated")
                if crc32_mpeg2_payload(pay) != struct.unpack("<I", tr)[0]:
                    crc_bad += 1
                crc_checked += 1
                blobs[plane] += pay
        return bytes(blobs[0]) + bytes(blobs[1]), crc_bad, crc_checked


def decode_capture_payload(payload: bytes, frames: int, frame_mode: int = FRAME_MODE_STD) -> np.ndarray:
    """Block-major GET_CAPTURE payload -> (frames, 4) int32 codes [A, B, C, D].

    First frames*8 B are plane 0 (A/B word pairs), then plane 1 (C/D), same
    span. STD geometry: 24-bit MSB-justified, code = word >> 8. HEX16: 16-bit
    right-aligned, code = sign-extended low half."""
    words = np.frombuffer(payload, dtype="<i4")
    if words.size != frames * 4:
        raise ProtoError(f"GET_CAPTURE delivered {words.size * 4} B, expected {frames * 16}")
    ab = words[0:2 * frames].reshape(frames, 2)
    cd = words[2 * frames:4 * frames].reshape(frames, 2)
    joined = np.column_stack((ab[:, 0], ab[:, 1], cd[:, 0], cd[:, 1])).astype(np.int64)
    if frame_mode == FRAME_MODE_HEX16:
        return joined.astype(np.int16).astype(np.int64)
    return joined >> 8


def find_messor_usb_port():
    """Auto-detect the Messor CDC port by USB VID:PID."""
    try:
        import serial.tools.list_ports as lp
        for p in lp.comports():
            if p.vid == MESSOR_USB_VID and p.pid == MESSOR_USB_PID:
                return p.device
    except Exception:
        pass
    return None


# ---- the DAQ driver ---------------------------------------------------------
class MessorDriver(DAQDriver):

    # Same 16-entry table as the MFLI driver: the GUI builds the rate combo
    # from MFLIDriver.MFLISamplingRates and the stored index is used for every
    # DAQ type, and background_controller computes sampleLength from
    # SamplingRates[index]. Keeping the table identical makes the index math
    # consistent; the actual Messor rate is mapped in configureForMeasurement.
    SamplingRates = (6.0E7, 3.0E7, 1.5E7, 7.5E6,
                     3.75E6, 1.88E6, 9.38E5, 4.69E5,
                     2.34E5, 1.17E5, 5.86E4, 2.93E4,
                     1.46E4, 7.32E3, 3.66E3, 1.83E3)

    # Rates this driver actually uses (fs enum 0..3). 768 kHz (HEX16) is
    # excluded in v1: capture-only on the firmware and a different decode.
    MESSOR_FS_HZ = (48000, 96000, 192000, 384000)

    REFERENCE_CHANNEL = 0     # A
    INTERFEROGRAM_CHANNEL = 1  # B

    def __init__(self):
        print("Messor driver initializing...")
        super().__init__()
        self._lock = threading.Lock()
        self._link = None
        self._captureMaxFrames = 0
        self._fsEnum = 0
        self._frames = 0
        self._configError = None
        self._armedSeq = None
        self._preampGain = PREAMP_GAIN_X1

    # ---- connection ---------------------------------------------------------
    def _transport_candidates(self, deviceName, serverHost):
        """Ordered list of ("serial"|"tcp", arg) candidates from the address.

        Address forms: "" / "usb" / "auto" -> USB auto-detect (+ default
        by-id path); "tcp:host" or a bare host/IP -> TCP; "/dev/..." or
        "COMx" -> serial port. serverHost, when non-empty, is tried first as
        TCP (the BackgroundController always passes it)."""
        cands = []
        if serverHost:
            cands.append(("tcp", str(serverHost).strip()))
        addr = (deviceName or "").strip()
        if addr.startswith("tcp:"):
            cands.append(("tcp", addr[4:].strip()))
        elif addr.startswith("/") or re.match(r"(?i)^COM\d+$", addr):
            cands.append(("serial", addr))
        elif addr.lower() in ("", "usb", "auto", "messor"):
            port = find_messor_usb_port()
            if port:
                cands.append(("serial", port))
            cands.append(("serial", DEFAULT_SERIAL_PORT))
        else:
            cands.append(("tcp", addr))  # bare hostname / IP
        return cands

    def _open_transport(self, kind, arg):
        if kind == "serial":
            return SerialTransport(arg)
        return TcpTransport(arg, TCP_PORT)

    def tryConnect(self, deviceName="", serverHost="", *args, **kwargs) -> bool:
        logging.info(f"Messor driver: trying to connect (address='{deviceName}', serverHost='{serverHost}')")
        self.isConnected = False
        for kind, arg in self._transport_candidates(deviceName, serverHost):
            try:
                transport = self._open_transport(kind, arg)
            except Exception as e:
                logging.info(f"Messor driver: cannot open {kind} {arg}: {e}")
                continue
            try:
                transport.drain(quiet=0.12, limit=1.0)
                link = MeasClient(transport)
                info = None
                # the first frame after (re)open can be swallowed by the
                # device's stale parser state; retry the read a few times
                for _ in range(5):
                    try:
                        info = link.get_info(timeout=1.0)
                        break
                    except ProtoError:
                        continue
                if info is None or info["proto_version"] != 2:
                    raise ProtoError(f"bad handshake: {info}")
                self._captureMaxFrames = info["capture_max_frames"]
                if self._captureMaxFrames <= 0:
                    raise ProtoError("device reports capture_max_frames = 0 "
                                     "(no PSRAM capture store): cannot acquire")
                # make sure the ring free-runs (idempotent; re-applies the last
                # accepted configure, may take ~1 s for the LRCK witness)
                acq = None
                for _ in range(5):
                    acq = link.acq_ctl(1)
                    if acq["status"] == 0:
                        break
                    if acq["status"] != 1:  # BUSY is retryable; the rest is not
                        raise ProtoError(f"ACQ_CTL start refused, status={acq['status']}")
                    # BUSY can also mean a capture left ARMING by a previous
                    # session (e.g. after a force-close disconnect): only
                    # TRIG_CFG in_edge=0 cancels that arm, so do it before retry
                    try:
                        link.trig_cfg(0, 0, timeout=1.0)
                    except Exception:
                        pass
                    time.sleep(0.5)
                if acq is None or acq["status"] != 0:
                    raise ProtoError(f"ACQ_CTL start still BUSY after retries")
                self._link = link
                self.isConnected = True
                print(f"Messor DAQ connected via {kind} {arg} "
                      f"(proto v{info['proto_version']}, max {self._captureMaxFrames} frames)")
                logging.info(f"Messor driver: connected via {kind} {arg}, "
                             f"capture_max_frames={self._captureMaxFrames}")
                return True
            except Exception as e:
                print(f"Messor connect via {kind} {arg} failed: {e}")
                logging.info(f"Messor driver: connect via {kind} {arg} failed: {e}")
                try:
                    transport.close()
                except Exception:
                    pass
        self._link = None
        self.isConnected = False
        return False

    def disconnect(self):
        # Never block the caller (GUI thread) behind a long acquisition:
        # try the lock briefly; if a measure holds it, closing the transport
        # underneath makes the in-flight _acquire fail via ProtoError and unwind.
        acquired = self._lock.acquire(timeout=5.0)
        try:
            link = self._link
            self._link = None
            self.isConnected = False
            if link is not None:
                if acquired:
                    try:
                        link.trig_cfg(0, 0, timeout=1.0)  # cancel any pending arm
                    except Exception:
                        pass
                    try:
                        link.acq_ctl(0, timeout=3.0)
                    except Exception:
                        pass
                try:
                    link._t.close()
                except Exception:
                    pass
            logging.info("Messor driver: disconnected")
        finally:
            if acquired:
                self._lock.release()

    # ---- configuration ------------------------------------------------------
    def _mapRate(self, samplingFreqIndex, sampleLength):
        """Map a GUI rate-table index to the best Messor rate.

        sampleLength was computed by the app as duration * SamplingRates[index],
        so duration = sampleLength / SamplingRates[index] and the frame count
        that preserves the scan is duration * fs_messor. Pick the LARGEST
        supported fs whose frame count fits the capture ceiling (clamping
        would silently shorten the scan). Returns (fs_enum, fs_hz, frames)
        or None if even 48 kHz overflows."""
        f_tab = float(self.SamplingRates[int(samplingFreqIndex)])
        duration = float(sampleLength) / f_tab
        best = None
        for enum, fs in enumerate(self.MESSOR_FS_HZ):
            frames = max(1, int(round(duration * fs)))
            if frames <= self._captureMaxFrames:
                best = (enum, fs, frames)  # ascending: last fitting = largest fs
        return best

    def configureForMeasurement(self, samplingFreqIndex, sampleLength, triggerEnabled, triggerLevel,
                                triggerReference, triggerHysteresis):
        # The Messor firmware has no analog level trigger: triggerLevel (mV),
        # triggerReference (%) and triggerHysteresis (mV) are accepted but not
        # used. With triggerEnabled the capture is armed on the external TRG_IN
        # BNC edge (see armTrigger); without it a software trigger is used.
        logging.info(f"Messor driver: configure. Freq index: {samplingFreqIndex}, "
                     f"sample length: {sampleLength}, triggered: {triggerEnabled} "
                     f"(level/reference/hysteresis ignored: no analog trigger on Messor; "
                     f"triggered mode uses the TRG_IN BNC edge)")
        with self._lock:
            self.triggerEnabled = bool(triggerEnabled)
            self._armedSeq = None
            mapped = self._mapRate(samplingFreqIndex, sampleLength)
            if mapped is None:
                self._configError = (f"scan too long for Messor capture store: "
                                     f"{float(sampleLength) / float(self.SamplingRates[int(samplingFreqIndex)]):.2f} s "
                                     f"> {self._captureMaxFrames / self.MESSOR_FS_HZ[0]:.1f} s max at 48 kHz")
                self.lastReferenceData = None
                self.lastInterferogramData = None
                logging.info(f"Messor driver: {self._configError}")
                return
            self._fsEnum, fs_hz, self._frames = mapped
            self.currentMeasurementFrequency = float(fs_hz)
            self.currentMeasurementPointsCount = int(self._frames)
            self._configError = None
            try:
                link = self._link
                if link is None:
                    raise ProtoError("not connected")
                seq0 = link.get_status()["cfg_seq"]
                link.configure(self._fsEnum)  # async post; mirrors move on dequeue
                deadline = time.perf_counter() + 8.0  # SAI restart can take ~1 s
                while time.perf_counter() < deadline:
                    st = link.get_status()
                    if st["cfg_seq"] != seq0 and st["cfg_busy"] == 0:
                        break
                    time.sleep(0.1)
                st = link.get_status()
                if st["cfg_seq"] == seq0:
                    raise ProtoError("CONFIGURE was not dequeued within 8 s")
                if st["cfg_status"] != 0:
                    raise ProtoError(f"CONFIGURE refused, cfg_status={st['cfg_status']}")
                logging.info(f"Messor driver: index {samplingFreqIndex} "
                             f"({self.SamplingRates[int(samplingFreqIndex)]:.3g} Hz) -> "
                             f"{fs_hz} Hz, {self._frames} frames "
                             f"(scan duration preserved, frame_mode STD)")
            except Exception as e:
                self._configError = f"configure failed: {e}"
                self.lastReferenceData = None
                self.lastInterferogramData = None
                logging.info(f"Messor driver: {self._configError}")

    # ---- trigger ------------------------------------------------------------
    @staticmethod
    def _post_trigger(link, frames: int):
        """Post a TRIGGER; return (capture_seq it registered under, pre-post seq).

        The 0x02 post is asynchronous (host_proto.h): the status mirrors only
        move when the gatekeeper dequeues, so poll (bounded) until capture_seq
        advances past the pre-post value. Without this, a DONE left over from
        the PREVIOUS capture (same frame count) could be mistaken for ours and
        its stale span would be served by GET_CAPTURE. Returns (None, seq0) if
        the post is not observed within 2 s (wedged gatekeeper); callers then
        fail closed by requiring capture_seq != seq0."""
        seq0 = link.get_status()["capture_seq"]
        link.trigger(frames)
        deadline = time.perf_counter() + 2.0
        while time.perf_counter() < deadline:
            seq = link.get_status()["capture_seq"]
            if seq != seq0:
                return seq, seq0
            time.sleep(0.02)
        return None, seq0

    def armTrigger(self):
        """Pre-arm on the external TRG_IN edge. Non-blocking: the TRIGGER post
        returns immediately and the device waits in ARMING for the edge."""
        if not self.triggerEnabled:
            logging.info("Messor driver: trigger disabled, standalone software trigger will be used")
            return
        try:
            with self._lock:
                if self._link is None or self._configError:
                    return
                self._link.trig_cfg(in_edge=1, out_mode=0)  # rising edge on TRG_IN
                self._armedSeq, _ = self._post_trigger(self._link, self._frames)
                st = self._link.get_status()
                print(f"Messor: armed on TRG_IN edge (capture_seq={self._armedSeq}, "
                      f"state={st['capture_state']}, frames={self._frames})")
                logging.info(f"Messor driver: armed on TRG_IN edge, capture_seq={self._armedSeq}")
        except Exception as e:
            print(f"Messor armTrigger failed: {e}")
            logging.info(f"Messor driver: armTrigger failed: {e}")
            self._armedSeq = None

    # ---- acquisition --------------------------------------------------------
    def measureDataWithPrearmedTrigger(self) -> str:
        return self._acquire(prearmed=True)

    def measureDataStandaloneMethod(self) -> str:
        return self._acquire(prearmed=False)

    def _fail(self, status: str) -> str:
        self.lastReferenceData = None
        self.lastInterferogramData = None
        return status

    def _acquire(self, prearmed: bool) -> str:
        with self._lock:
            if self._configError:
                print(f"Messor: {self._configError}")
                return self._fail("acquisition failed")
            if self._link is None or not self.isConnected:
                return self._fail("acquisition failed")
            try:
                frames = int(self._frames)
                fs = float(self.currentMeasurementFrequency)
                captureDeadline = frames / fs + 2.0  # same budget as the other drivers
                startTime = datetime.now()
                print(f"Messor: acquiring {frames} frames @ {fs:.0f} Hz "
                      f"(max capture {captureDeadline:.1f} s)")
                link = self._link
                # issue (or reuse) the capture request
                if not prearmed or self._armedSeq is None:
                    link.trig_cfg(in_edge=0, out_mode=0)  # software trigger mode; also cancels a stale arm
                    targetSeq, seq0 = self._post_trigger(link, frames)
                    self._armedSeq = None
                else:
                    targetSeq = self._armedSeq
                    seq0 = None

                degraded = False
                while True:
                    st = link.get_status()
                    cs = st["capture_state"]
                    # never accept a DONE that predates our TRIGGER post
                    # (stale span from the previous capture)
                    ours = (st["frames_req"] == frames and st["frames_done"] >= frames
                            and (seq0 is None or st["capture_seq"] != seq0)
                            and (targetSeq is None or st["capture_seq"] == targetSeq))
                    if cs == CAP_DONE and ours:
                        break
                    if cs in (CAP_OVERFLOW, CAP_ERROR):
                        print(f"Messor: capture state {cs}, status {st['capture_status']}")
                        return self._fail("acquisition failed")
                    elapsed = (datetime.now() - startTime).total_seconds()
                    if elapsed > captureDeadline:
                        print("Messor: timeout")
                        return self._fail("acquisition timeout")
                    # no TRG_IN edge arrived: cancel the arm and fall back to a
                    # software trigger at half the deadline, so the app still
                    # gets a measurement instead of 100% failures; give the
                    # fallback capture a fresh full budget (long scans need it)
                    if (prearmed and self._armedSeq is not None and cs == CAP_ARMING
                            and not degraded and elapsed > captureDeadline / 2.0):
                        degraded = True
                        print("Messor: no TRG_IN edge within half the deadline; "
                              "falling back to software trigger")
                        logging.info("Messor driver: TRG_IN edge timeout, software trigger fallback")
                        link.trig_cfg(in_edge=0, out_mode=0)  # cancels the arm
                        targetSeq, seq0 = self._post_trigger(link, frames)  # immediate capture
                        self._armedSeq = None
                        startTime = datetime.now()
                        continue
                    time.sleep(0.05)

                st = link.get_status()
                frameMode = st["frame_mode"]
                # readout: source 1 = ring + per-chunk CRC32; give the body
                # its own generous budget (large spans take seconds over USB)
                bodyTimeout = max(20.0, frames * FRAME_BYTES / 1.5e6 + 5.0)
                result = link.get_capture_crc(0, frames, first_byte_timeout=10.0,
                                              body_timeout=bodyTimeout)
                if result is None:
                    print("Messor: GET_CAPTURE answered empty")
                    return self._fail("acquisition failed")
                payload, crcBad, crcChecked = result
                if crcBad:
                    print(f"Messor: {crcBad}/{crcChecked} chunks failed CRC")
                    logging.info(f"Messor driver: CRC failures {crcBad}/{crcChecked}")
                    return self._fail("acquisition failed")

                codes = decode_capture_payload(payload, frames, frameMode)
                voltsPerCode = ADC_VFS_V / (2.0 * FS_CODE_24) / self._preampGain
                volts = (codes * voltsPerCode).astype(np.float32)
                self.lastReferenceData = np.ascontiguousarray(volts[:, self.REFERENCE_CHANNEL])
                self.lastInterferogramData = np.ascontiguousarray(volts[:, self.INTERFEROGRAM_CHANNEL])
                print(f"Messor: data acquired, {frames} samples per channel, "
                      f"CRC ok ({crcChecked} chunks)")
                logging.info(f"Messor driver: acquired {frames} frames @ {fs:.0f} Hz, "
                             f"CRC {crcChecked - crcBad}/{crcChecked} ok")
                return "ok"
            except Exception as e:
                print(f"Messor acquisition failed: {e}")
                logging.info(f"Messor driver: acquisition failed: {e}")
                return self._fail("acquisition failed")
