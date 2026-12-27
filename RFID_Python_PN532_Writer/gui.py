import tkinter as tk
from tkinter import ttk
import ttkbootstrap as tb
import json
import math
import time
from pathlib import Path

COLORS = {"ok": "#00bc8c", "warn": "#f39c12", "error": "#e74c3c", "info": "#ffffff"}
RING_COLOR = "#5dade2"
ICONS = {"ok": "✔", "warn": "!", "error": "✖", "info": "•"}

# Global reference to the overlay so we can cancel it later
_overlay_window = None
_overlay = {}  # widgets of the overlay that change later

def show_overlay(cancel_state, title, data=None, card_type=None, timeout=30):
    global _overlay_window

    close_overlay()  # in case an old one is still open

    cancel_state["cancelled_by_user"] = False  # Reset the flag

    # Create overlay window
    _overlay_window = tk.Toplevel(app)
    _overlay_window.attributes("-topmost", True)
    _overlay_window.attributes("-alpha", 0.93)  # Set transparency
    _overlay_window.grab_set()
    _overlay_window.overrideredirect(True)
    _overlay_window.configure(bg='gray20')

    def sync_overlay(event=None):
        if _overlay_window:
            top = status_frame.winfo_height()  # keep the status dot visible
            _overlay_window.geometry(
                f"{app.winfo_width()}x{app.winfo_height() - top}+{app.winfo_rootx()}+{app.winfo_rooty() + top}"
            )

    sync_overlay()
    app.bind("<Configure>", sync_overlay)

    # Frame to center the content
    frame = ttk.Frame(_overlay_window, padding=30)
    frame.place(relx=0.5, rely=0.5, anchor="center")

    title_label = ttk.Label(frame, text=title, font=("Helvetica", 20, "bold"))
    title_label.pack(pady=(0, 10))

    # Countdown ring: gray track, colored arc and the seconds in the middle
    ring = tk.Canvas(frame, width=130, height=130)
    ring.configure(highlightthickness=0)
    ring.pack(pady=(0, 10))
    ring.create_oval(10, 10, 120, 120, outline="#444444", width=6)
    arc = ring.create_arc(10, 10, 120, 120, start=90, extent=359.9, style="arc",
                          outline=RING_COLOR, width=6)
    number = ring.create_text(65, 65, text=str(timeout), fill="#ffffff", font=("Helvetica", 32, "bold"))

    info_label = ttk.Label(frame, text=format_info(data, card_type), font=("Courier", 14), wraplength=520)
    info_label.pack(pady=(0, 10))

    label = ttk.Label(frame, text="Please place card on reader", font=("Helvetica", 16), wraplength=520)
    label.pack(pady=(0, 10))

    cancel_btn = ttk.Button(frame, text="Cancel", command=lambda: cancel_overlay(cancel_state))
    cancel_btn.pack()

    _overlay.update(title=title_label, info=info_label, label=label, button=cancel_btn,
                    ring=ring, arc=arc, number=number, mode="countdown")
    animate_ring(_overlay_window, time.monotonic(), timeout)

    app.update()  # <-- Ensures the overlay renders before the loop starts


def animate_ring(window, start, timeout):
    """countdown: arc gets shorter, working: arc spins, done: stops"""
    if _overlay_window is not window or _overlay["mode"] == "done":
        return
    ring, arc, number = _overlay["ring"], _overlay["arc"], _overlay["number"]
    passed = time.monotonic() - start

    if _overlay["mode"] == "countdown":
        left = max(0, timeout - passed)
        color = COLORS["error"] if left <= 5 else COLORS["warn"] if left <= 10 else RING_COLOR
        ring.itemconfig(arc, extent=359.9 * left / timeout, outline=color)
        ring.itemconfig(number, text=str(math.ceil(left)))
    else:
        ring.itemconfig(arc, start=(-passed * 300) % 360, extent=90, outline=COLORS["warn"])
        ring.itemconfig(number, text="")
    app.after(40, lambda: animate_ring(window, start, timeout))


def cancel_overlay(cancel_state):
    """Only for the Cancel button"""
    cancel_state["cancelled_by_user"] = True  # Set the flag to exit the loop
    close_overlay()


def close_overlay():
    global _overlay_window
    if _overlay_window is not None:
        _overlay_window.grab_release()
        _overlay_window.destroy()
        _overlay_window = None


def overlay_card_detected():
    if _overlay_window is not None:
        _overlay["mode"] = "working"
        _overlay["label"].config(text="Card detected, keep it on the reader...")
        _overlay["button"].config(state="disabled")  # too late to cancel


def show_result(level, title, data=None, card_type=None, uid=None, detail=""):
    """Same layout for success and failure, in the log and in the overlay"""
    info = format_info(data, card_type, uid)
    display_message(title, level)
    for line in (info + "\n" + detail).splitlines():
        if line:
            display_message("    " + line, "data")

    if _overlay_window is not None:
        _overlay["mode"] = "done"
        _overlay["ring"].itemconfig(_overlay["arc"], start=90, extent=359.9, outline=COLORS[level])
        _overlay["ring"].itemconfig(_overlay["number"], text=ICONS[level], fill=COLORS[level])
        _overlay["title"].config(text=title, foreground=COLORS[level])
        _overlay["info"].config(text=info)
        _overlay["label"].config(text=detail, foreground=COLORS[level])
        _overlay["button"].config(text="Close", state="normal", command=close_overlay)
        if level == "ok":  # success closes by itself, failures stay open
            window = _overlay_window
            app.after(2500, lambda: close_overlay() if _overlay_window is window else None)


def format_info(data=None, card_type=None, uid=None):
    lines = []
    if data is not None:
        lines.append(f"Data:      '{data}'")
    if card_type:
        lines.append(f"Card type: {card_type}")
    if uid:
        lines.append("UID:       " + ":".join(f"{b:02X}" for b in uid))
    return "\n".join(lines)


# Load configuration from cfg.json
def load_config():
    try:
        with open(Path(__file__).with_name("cfg.json"), "r") as file:
            return json.load(file)
    except FileNotFoundError:
        raise SystemExit("Configuration file cfg.json not found.")

# Constants
protocol_values = {
    "Classic": 0,
    "NTAG": 4,
    "Auto": 9
} 

# Functions
def display_message(msg, level="info"):
    if level != "data":
        msg = f"{time.strftime('%H:%M:%S')} {ICONS[level]} {msg}"
    print(msg, flush=True)
    read_area.config(state="normal")
    read_area.insert("end", msg + "\n", level)
    read_area.see("end")  # Scroll to the bottom
    read_area.config(state="disabled")
    app.update()

def clear_display():
    read_area.config(state="normal")
    read_area.delete("1.0", "end")
    read_area.config(state="disabled")

def set_status(level, text):
    """Dot at the top: ok = green, warn = orange, error = red"""
    status_dot.itemconfig(dot, fill=COLORS[level])
    status_label.config(text=text, foreground=COLORS[level])

# Callback functions
def clear_write_area():
    write_text.delete(0, tk.END)
    protocol_var.set(9)  # Reset to Auto
    clear_display() # Clear the read area

def get_write_values():
    return write_text.get(), protocol_var.get()

def set_write_values(content, protocol):
    write_text.delete(0, tk.END)
    write_text.insert(0, content)
    protocol_var.set(protocol)

def on_mousewheel(event):
    # Linux (Raspberry Pi) sends Button-4/5 instead of MouseWheel
    up = event.num == 4 or event.delta > 0
    canvas.yview_scroll(-1 if up else 1, "units")

def set_btns_to_default(default_btns: dict):
    for btn_name, btn_config in default_btns.items():
        action_btns[btn_name].config(state="normal",
            text=btn_config["text"], command=btn_config["command"])

# Load configuration
config_data = load_config()

# Initialize main application
app = tb.Window(themename="darkly")
app.title("NFC GUI")
app.geometry("700x780")
app.resizable(False, False)

# NFC status dot
status_frame = ttk.Frame(app, padding=(15, 8))
status_frame.pack(fill="x")
status_dot = tk.Canvas(status_frame, width=20, height=20)
status_dot.configure(highlightthickness=0)
status_dot.pack(side="left", padx=(0, 8))
dot = status_dot.create_oval(2, 2, 18, 18, fill=COLORS["warn"], outline="")
status_label = ttk.Label(status_frame, text="Connecting to NFC...", font=("Helvetica", 12, "bold"))
status_label.pack(side="left")

# Read Area
read_frame = ttk.LabelFrame(app, text="Read Area", padding=10)
read_frame.pack(fill="x", padx=10, pady=5)
read_area = tk.Text(read_frame, height=9, wrap="word", state="disabled")
read_area.pack(fill="x", padx=5, pady=5)
for level_name, color in COLORS.items():
    read_area.tag_configure(level_name, foreground=color)
read_area.tag_configure("data", foreground="#ffe08a", font=("Courier", 11, "bold"))

# Write Text Area with Clear Button and Protocol Selection
write_frame = ttk.LabelFrame(app, text="Write Text", padding=10)
write_frame.pack(fill="x", padx=10, pady=5)
write_text_frame = ttk.Frame(write_frame)
write_text_frame.pack(fill="x", padx=5, pady=5)

write_text = ttk.Entry(write_text_frame)
write_text.pack(side="left", fill="x", expand=True, padx=(0, 5))

clear_button = ttk.Button(write_text_frame, text="Clear", style="warning.TButton", command=clear_write_area)
clear_button.pack(side="left")

# Protocol Radio Buttons
protocol_var = tk.IntVar(value=protocol_values["Auto"])  # Default to Auto
protocol_frame = ttk.Frame(write_frame)
protocol_frame.pack(fill="x", padx=5, pady=5)

for protocol_name, protocol_value in protocol_values.items():
    ttk.Radiobutton(protocol_frame, text=protocol_name, value=protocol_value, variable=protocol_var).pack(side="left", padx=5)

# Control Buttons in a Single Row
button_frame = ttk.Frame(app, padding=10)
button_frame.pack(fill="x", padx=10, pady=5)

action_btns = {
    "init": ttk.Button(button_frame, text="Init NFC", style="danger.TButton"),
    "read": ttk.Button(button_frame, text="Read", style="primary.TButton"),
    "write": ttk.Button(button_frame, text="Write", style="success.TButton")
}

for button in action_btns.values():
    button.pack(side="left", fill="x", expand=True, padx=5)

# Scrollable Rooms Area
rooms_frame = ttk.LabelFrame(app, text="Rooms", padding=10)
rooms_frame.pack(fill="both", expand=True, padx=10, pady=5)

canvas = tk.Canvas(rooms_frame)
scrollbar = ttk.Scrollbar(rooms_frame, orient="vertical", command=canvas.yview)
scrollable_frame = ttk.Frame(canvas)

scrollable_frame.bind(
    "<Configure>",
    lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
)

canvas.create_window((0, 0), window=scrollable_frame, anchor="nw")
canvas.configure(yscrollcommand=scrollbar.set)

canvas.pack(side="left", fill="both", expand=True, padx=(0, 15))  # Add margin for scrollbar
scrollbar.pack(side="right", fill="y")

# Bind mouse wheel scrolling
for wheel_event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
    canvas.bind_all(wheel_event, on_mousewheel)

# Dynamic Room Buttons
for room_name, room_data in config_data["rooms"].items():
    room_frame = ttk.LabelFrame(scrollable_frame, text=f"Room: {room_name}", padding=10)
    room_frame.pack(fill="x", padx=10, pady=5)
    
    button_container = ttk.Frame(room_frame)
    button_container.pack(fill="both", padx=5, pady=5)

    # Create buttons with grid layout
    max_columns = 5
    row = 0
    column = 0
    for item_name, item_content in room_data["items"].items():
        button = ttk.Button(
            button_container, 
            text=item_name, 
            style="secondary.TButton", 
            command=lambda c=item_content, p=room_data["protocol"]: set_write_values(c, p)
        )
        button.grid(row=row, column=column, padx=5, pady=5, sticky="ew")
        button_container.columnconfigure(column, weight=1)  # Ensure buttons stretch to fill space
        
        column += 1
        if column >= max_columns:
            column = 0
            row += 1

if __name__ == "__main__":
    # Run the application
    app.mainloop()