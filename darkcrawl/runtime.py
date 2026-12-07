# runtime.py
import logging
import threading

stop_event = threading.Event()

def request_stop(signum, frame):
    if stop_event.is_set():
        raise KeyboardInterrupt  # second Ctrl+C: stop immediately
    stop_event.set()
    logging.warning("Stop requested, finishing the current page (Ctrl+C again to force quit)...")
