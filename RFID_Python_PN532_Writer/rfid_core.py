import logging
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic, sleep

import board
import busio

from adafruit_pn532.adafruit_pn532 import MIFARE_CMD_AUTH_A, BusyError
from adafruit_pn532.i2c import PN532_I2C

classic_read_block = 1
ntag_read_block = 4
max_bytes = {0: 15, 4: 4}  # what fits on the card: Classic 15, NTAG 4

# Optional: connect the PN532 reset pin to a free GPIO and enter it here, e.g. "D20".
# A frozen chip can then be restarted without unplugging it.
RESET_PIN = None
reset = None
i2c = None

# All PN532 calls run in this one thread, so a frozen reader cannot freeze the window
nfc_thread = ThreadPoolExecutor(max_workers=1)

# health_log.debug(...)           -> terminal only, to follow the execution
# health_log.info/warning/error   -> terminal and nfc_health.log (no card data in there)
health_log = logging.getLogger("nfc_health")
health_log.setLevel(logging.DEBUG)
health_log.propagate = False
_handler = RotatingFileHandler(
    Path(__file__).with_name("nfc_health.log"), maxBytes=500_000, backupCount=3)
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
_handler.setLevel(logging.INFO)
health_log.addHandler(_handler)
_terminal = logging.StreamHandler(sys.stdout)
_terminal.setFormatter(logging.Formatter("%(asctime)s   [nfc] %(message)s", "%H:%M:%S"))
health_log.addHandler(_terminal)


def rfid_present(pn532: PN532_I2C) -> bytearray:
    """
    checks if the card is present inside the box
    @return: (bytearray) with uid or empty value.
    """
    uid = b''
    if pn532:
        try:
            uid = pn532.read_passive_target(timeout=0.5)  # read the card
        except (RuntimeError, OSError, BusyError) as err:
            health_log.warning("rfid_present: %r", err)

    return uid


def rfid_alive(pn532: PN532_I2C) -> bool:
    """
    checks if the reader still answers, no card needed.
    rfid_present cannot tell this: "no card" and "reader is dead" look the same there
    """
    for _ in range(2):  # one bad answer is not enough to call it dead
        try:
            if pn532.firmware_version:
                # After a short power dip the chip may have lost this setting
                pn532.SAM_configuration()
                return True
        except Exception as err:
            health_log.warning("rfid_alive: %r", err)
        sleep(0.1)
    return False


def authenticate(uid: bytearray, pn532: PN532_I2C) -> bool:
    key = [0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]
    rc = False
    if pn532:
        try:
            rc = pn532.mifare_classic_authenticate_block(
                uid, classic_read_block, MIFARE_CMD_AUTH_A, key)
        except Exception:
            pass  # normal for ntag, it needs no authentication
    health_log.debug("authenticate: %s", "ok, Classic card" if rc else "not accepted, treated as NTAG")

    return rc


def rfid_read(uid: bytearray, pn532: PN532_I2C) -> str:
    """
    Reads data written on the card
    """
    read_data = "x"
    if not pn532:
        return read_data

    auth = authenticate(uid, pn532)

    try:
        # Switch between ntag and classic
        if auth:  # True for classic and False for ntags
            data = pn532.mifare_classic_read_block(classic_read_block)
        else:
            data = pn532.ntag2xx_read_block(ntag_read_block)

        health_log.debug("rfid_read: raw bytes from card: %s", bytes(data) if data else data)
        if data:
            # get useful data only
            text = data.decode('utf-8').split('\x00')[0].strip()
            if text.isprintable():
                read_data = text

    except Exception as e:
        health_log.warning("rfid_read: %r", e)

    return read_data


def get_rfid_configurations(pn532 : PN532_I2C) -> str:
    try:
        ic, ver, rev, support = pn532.firmware_version
        sleep(0.5)
        pn532.SAM_configuration()  # Configure PN532 to communicate with cards
        return "Found PN532 with firmware version: {0}.{1}".format(ver, rev)
    except Exception as err:
        health_log.warning("get_rfid_configurations: %r", err)
        return "failed to init rfid! try again"


def init_rfid() -> "PN532_I2C | None":
    # I2C connection:
    global i2c, reset
    health_log.debug("init_rfid: opening I2C bus...")
    try:
        if RESET_PIN and reset is None:
            from digitalio import DigitalInOut
            reset = DigitalInOut(getattr(board, RESET_PIN))
        i2c = busio.I2C(board.SCL, board.SDA)
        sleep(1)
        health_log.debug("init_rfid: I2C open, looking for the PN532...")
        pn532 = PN532_I2C(i2c, reset=reset, debug=False)  # fails if the reader is dead
        return pn532
    except Exception as err:
        health_log.warning("init_rfid: %r", err)
        if i2c:
            i2c.deinit()  # close it, the next attempt opens it again
            i2c = None
        return None


def stored_text(data: str, protocol: int) -> str:
    """
    @return: the part of the text that fits on the card
    """
    return data.strip().encode('utf-8')[:max_bytes[protocol]].decode('utf-8', errors='ignore')


def rfid_write(pn532: PN532_I2C, data: str, protocol: int=0) -> bool:
    if not pn532:
        return False

    data = bytearray(stored_text(data, protocol).encode('utf-8'))

    while len(data) < 16:
        data.append(0)

    health_log.debug("rfid_write: selecting the card again...")
    uid = wait_for_card(pn532)
    if not uid:
        health_log.warning("rfid_write: card removed or reader not answering")
        return False

    rc = False
    try:
        if protocol == 4:  # NTAG
            data = data[:4]
            health_log.debug("rfid_write: writing NTAG page %s: %s", ntag_read_block, bytes(data))
            rc = pn532.ntag2xx_write_block(ntag_read_block, data)
        elif protocol == 0:  # Classic
            auth = authenticate(uid, pn532)
            sleep(0.5)
            if not auth:
                health_log.warning("rfid_write: authentication failed")
                return False
            health_log.debug("rfid_write: writing Classic block %s: %s", classic_read_block, bytes(data))
            rc = pn532.mifare_classic_write_block(classic_read_block, data)

    except Exception as e:
        health_log.warning("rfid_write: %r", e)
        return False

    health_log.debug("rfid_write: card answered %s", rc)
    return bool(rc)


def wait_for_card(pn532: PN532_I2C, timeout: float = 3) -> bytearray:
    """
    finds a card again that is already on the reader (not the time to place it,
    that is CARD_TIMEOUT in main.py)
    """
    end = monotonic() + timeout
    while monotonic() < end:
        uid = rfid_present(pn532)
        # Try again if no card is available.
        if uid:
            return uid
    return b''


def pi_power_state() -> str:
    """
    throttled=0x0 is good, anything else hints at under-voltage or overheating
    """
    try:
        return subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                              text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"