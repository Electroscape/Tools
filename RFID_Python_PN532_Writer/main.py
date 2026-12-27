from gui import (app, action_btns, protocol_values, display_message,
                 clear_display, set_btns_to_default, set_write_values, get_write_values, show_overlay,
                 overlay_card_detected, show_result, set_status)
from rfid_core import (init_rfid, get_rfid_configurations, rfid_present, rfid_read, authenticate, rfid_write,
                       rfid_alive, wait_for_card, stored_text, pi_power_state, nfc_thread, health_log)
from time import sleep, monotonic
import os

# Global Variables
pn532 = None
cancel_state = {"cancelled_by_user": False}
nfc_busy = False     # True while init, read or write is running
nfc_online = None    # None = not known yet
frozen_call = None   # call that never came back
last_check = 0
last_print = None
CARD_TIMEOUT = 30    # seconds to place the card on the reader


class NfcError(Exception):
    """The reader does not answer"""


def nfc_call(func, *args, timeout=6):
    """Runs one function of rfid_core in the background and keeps the window alive meanwhile"""
    global frozen_call
    if frozen_call and not frozen_call.done():
        raise NfcError("still frozen")

    call = nfc_thread.submit(func, *args)
    start = monotonic()
    while not call.done():
        if monotonic() - start > timeout:
            frozen_call = call
            raise NfcError(f"frozen in {func.__name__}")
        app.update()
        sleep(0.02)
    if func not in (rfid_present, rfid_alive):  # these two run all the time
        health_log.debug("%s finished after %.1f s", func.__name__, monotonic() - start)
    return call.result()


def card_present():
    """Like rfid_present, but also notices when the reader dies while waiting"""
    global last_check
    if monotonic() - last_check > 2:
        if not nfc_call(rfid_alive, pn532):
            raise NfcError("no answer while waiting for a card")
        last_check = monotonic()
    return nfc_call(rfid_present, pn532)


def print_time_left(deadline):
    """Prints every 5 seconds that the app is still waiting"""
    global last_print
    left = round(deadline - monotonic())
    if left % 5 == 0 and left != last_print:
        last_print = left
        health_log.debug("waiting for a card, %s s left", left)


def set_nfc_online(online, reason=""):
    """Updates dot, buttons and log file"""
    global pn532, nfc_online
    if not online:
        pn532 = None
    if online != nfc_online:
        nfc_online = online
        if online:
            health_log.info("ONLINE")
            set_status("ok", "NFC online")
        else:
            health_log.error("OFFLINE: %s | power: %s", reason, pi_power_state())
            set_status("error", "NFC offline - please unplug and re-plug the reader")
            display_message("NFC offline - please unplug and re-plug the reader", "error")
    reset_btns()


def reset_btns():
    set_btns_to_default(default_btns)
    if not pn532:
        action_btns["read"].config(state="disabled")
        action_btns["write"].config(state="disabled")


def disable_btns(active, text):
    for button in action_btns.values():
        button.config(state="disabled")
    action_btns[active].config(text=text)


def check_nfc():
    """Runs every 2 seconds: is the reader alive? If it is offline, try to reconnect"""
    try:
        if nfc_busy:
            pass  # read and write check it themselves
        elif not pn532:
            gui_init_nfc(show=False)
        elif not nfc_call(rfid_alive, pn532):
            set_nfc_online(False, "no answer to health check")
    except NfcError as err:
        set_nfc_online(False, err)
    finally:
        app.after(2000, check_nfc)


def gui_init_nfc(show=True):
    global pn532, nfc_busy
    if nfc_busy:
        display_message("Already connecting, please wait...")
        return
    nfc_busy = True

    if show:
        clear_display()
        disable_btns("init", "Initializing...")
        display_message("Init NFC...")

    reason = "init failed"
    try:
        pn532 = nfc_call(init_rfid, timeout=15)
        if pn532:
            # Get configuration from the NFC device
            msg = nfc_call(get_rfid_configurations, pn532)
            if msg.startswith("failed"):
                pn532 = None
            else:
                display_message(msg)
                display_message("NFC Initialized Successfully", "ok")
    except NfcError as err:
        pn532, reason = None, err
    finally:
        nfc_busy = False

    if show and not pn532:
        display_message("NFC Initialization Failed, retrying automatically...", "error")
    set_nfc_online(bool(pn532), reason)


def gui_read_nfc() -> bool:
    global nfc_busy
    clear_display()
    if not pn532:
        display_message("NFC not initialized, please initialize first.", "warn")
        return False

    nfc_busy = True
    disable_btns("read", "Reading...")
    display_message("Reading NFC, place card on the reader...")

    # Show overlay box
    show_overlay(cancel_state, "READ CARD", timeout=CARD_TIMEOUT)

    try:
        deadline = monotonic() + CARD_TIMEOUT
        while not cancel_state["cancelled_by_user"] and monotonic() < deadline:
            print_time_left(deadline)
            sleep(0.05)
            app.update()
            # Wait for card to be present
            card_uid = card_present()

            # Card detected
            if card_uid and not cancel_state["cancelled_by_user"]:
                overlay_card_detected()
                health_log.debug("card found, uid: %s", card_uid.hex(":"))
                display_message("Card detected, reading data...")

                card_read = nfc_call(rfid_read, card_uid, pn532)
                if card_read == "x":
                    if not nfc_call(rfid_alive, pn532):
                        raise NfcError("no answer after read")
                    show_result("error", "READ FAILED", uid=card_uid,
                                detail="Please try again. A new card without text, or one with just 'x', also ends here.")
                    return False

                protocol = "Classic" if nfc_call(authenticate, card_uid, pn532) else "NTAG"
                set_write_values(card_read, protocol_values[protocol])
                show_result("ok", "READ OK", card_read, protocol, card_uid)
                return True

        if cancel_state["cancelled_by_user"]:
            display_message("NFC read canceled by user.", "warn")
        else:
            show_result("warn", "READ TIMED OUT", detail=f"No card was placed within {CARD_TIMEOUT} seconds, nothing was read.")
    except NfcError as err:
        set_nfc_online(False, err)
        show_result("error", "READ FAILED", detail="Reader not responding, please unplug and re-plug it.")
    finally:
        nfc_busy = False
        reset_btns()
    return False


def gui_write_nfc():
    global nfc_busy
    clear_display()
    content, protocol = get_write_values()
    if not pn532:
        display_message("NFC not initialized, please initialize first.", "warn")
        return False
    elif not protocol < 9:
        display_message(
            "Cannot write to NFC with protocol 'Auto', please select a protocol", "warn")
        display_message("Check card type via 'Read' and try again", "warn")
        return False
    elif not content.strip():
        display_message(
            "Text field is empty, please enter text to write to the NFC card", "warn")
        return False

    protocol_name = [
        name for name, value in protocol_values.items() if value == protocol][0]
    if stored_text(content, protocol) != content.strip():
        display_message(f"Text is too long for {protocol_name}, only the part below is written", "warn")
    content = stored_text(content, protocol)

    nfc_busy = True
    disable_btns("write", "Writing...")
    display_message(f"Writing '{content}' to {protocol_name}, place card on the reader...")

    # Show overlay box with the data to be written
    show_overlay(cancel_state, "WRITE CARD", content, protocol_name, timeout=CARD_TIMEOUT)

    try:
        deadline = monotonic() + CARD_TIMEOUT
        while not cancel_state["cancelled_by_user"] and monotonic() < deadline:
            print_time_left(deadline)
            sleep(0.05)
            app.update()
            # Wait for card to be present
            card_uid = card_present()

            # Card detected
            if card_uid and not cancel_state["cancelled_by_user"]:
                overlay_card_detected()
                health_log.debug("card found, uid: %s", card_uid.hex(":"))
                display_message("Card detected, writing data...")

                is_success = nfc_call(rfid_write, pn532, content, protocol, timeout=15)
                if not is_success:
                    if not nfc_call(rfid_alive, pn532):
                        raise NfcError("no answer after write")
                    show_result("error", "WRITE FAILED", content, protocol_name, card_uid,
                                f"Hold the card still and check that it is a {protocol_name} card.")
                    return False

                health_log.debug("write reported success, reading back to verify...")
                # Read the card again to check what is really on it
                check_uid = nfc_call(wait_for_card, pn532)
                card_read = nfc_call(rfid_read, check_uid, pn532) if check_uid == card_uid else None
                if card_read == content:
                    show_result("ok", "WRITE OK, verified", content, protocol_name, card_uid)
                elif card_read is None or card_read == "x":
                    show_result("warn", "WRITTEN, BUT NOT VERIFIED", content, protocol_name, card_uid,
                                "Card could not be read again, please check it with 'Read Card'.")
                else:
                    show_result("error", "WRITE FAILED", content, protocol_name, card_uid,
                                f"Card now contains '{card_read}'")
                return card_read == content

        if cancel_state["cancelled_by_user"]:
            display_message("NFC write canceled by user.", "warn")
        else:
            show_result("warn", "WRITE TIMED OUT", content, protocol_name,
                        detail=f"No card was placed within {CARD_TIMEOUT} seconds, nothing was written.")
    except NfcError as err:
        set_nfc_online(False, err)
        show_result("error", "WRITE FAILED", content, protocol_name,
                    detail="Reader not responding, please unplug and re-plug it.")
    finally:
        nfc_busy = False
        reset_btns()
    return False


def close_app():
    # Ends the app even if a frozen reader still blocks the background thread
    app.destroy()
    os._exit(0)


# Initialize Action Buttons
default_btns = {
    "init": {"text": "Init NFC", "command": gui_init_nfc},
    "read": {"text": "Read Card", "command": gui_read_nfc},
    "write": {"text": "Write", "command": gui_write_nfc}
}

reset_btns()
app.protocol("WM_DELETE_WINDOW", close_app)

# Schedule the function to Initialize NFC after the main loop starts
app.after(1, gui_init_nfc)
app.after(2000, check_nfc)

# Run the app
app.mainloop()