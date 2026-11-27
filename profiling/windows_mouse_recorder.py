#!/usr/bin/env python3
"""Record mouse-only Windows Raw Input to a user-selected local JSONL file."""

import argparse
import ctypes
import json
import os
import queue
import sys
import threading
import time


def record_windows(path):
    if sys.platform != "win32":
        raise RuntimeError("The recorder must run on Windows.")

    from ctypes import wintypes
    import msvcrt

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    lresult = ctypes.c_ssize_t
    wndproc = ctypes.WINFUNCTYPE(lresult, wintypes.HWND, wintypes.UINT,
                                wintypes.WPARAM, wintypes.LPARAM)

    class WndClass(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT), ("lpfnWndProc", wndproc),
            ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
        ]

    class RawInputDevice(ctypes.Structure):
        _fields_ = [("usage_page", wintypes.USHORT), ("usage", wintypes.USHORT),
                    ("flags", wintypes.DWORD), ("target", wintypes.HWND)]

    class RawInputHeader(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("size", wintypes.DWORD),
                    ("device", wintypes.HANDLE), ("wparam", wintypes.WPARAM)]

    class ButtonFields(ctypes.Structure):
        _fields_ = [("flags", wintypes.USHORT), ("data", wintypes.USHORT)]

    class ButtonUnion(ctypes.Union):
        _fields_ = [("buttons", wintypes.ULONG), ("fields", ButtonFields)]

    class RawMouse(ctypes.Structure):
        _fields_ = [("flags", wintypes.USHORT), ("buttons", ButtonUnion),
                    ("raw_buttons", wintypes.ULONG), ("dx", wintypes.LONG),
                    ("dy", wintypes.LONG), ("extra", wintypes.ULONG)]

    class RawInput(ctypes.Structure):
        _fields_ = [("header", RawInputHeader), ("mouse", RawMouse)]

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WndClass)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
        wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = lresult
    user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RawInputDevice),
                                              wintypes.UINT, wintypes.UINT]
    user32.RegisterRawInputDevices.restype = wintypes.BOOL
    user32.GetRawInputData.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPVOID,
                                      ctypes.POINTER(wintypes.UINT), wintypes.UINT]
    user32.GetRawInputData.restype = wintypes.UINT
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                  wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = lresult
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                    wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT,
                                          wintypes.WPARAM, wintypes.LPARAM]
    user32.PostThreadMessageW.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]

    errors = queue.Queue()
    ready = threading.Event()
    state = {"window": None}
    started = time.monotonic_ns()

    with open(path, "x", encoding="utf-8", buffering=65536) as output:
        output.write(json.dumps({"type": "header", "version": 1,
                                 "time_unit": "seconds", "motion_unit": "raw_counts"}) + "\n")

        def worker():
            try:
                @wndproc
                def callback(hwnd, message, wparam, lparam):
                    if message == 0x00FF:  # WM_INPUT
                        try:
                            size = wintypes.UINT(ctypes.sizeof(RawInput))
                            raw = RawInput()
                            result = user32.GetRawInputData(
                                wintypes.HANDLE(lparam), 0x10000003,
                                ctypes.byref(raw), ctypes.byref(size),
                                ctypes.sizeof(RawInputHeader))
                            if result == 0xFFFFFFFF:
                                raise ctypes.WinError(ctypes.get_last_error())
                            if raw.header.type == 0:
                                if raw.mouse.flags & 1:
                                    raise RuntimeError("Absolute mouse input is not supported.")
                                fields = raw.mouse.buttons.fields
                                wheel = ctypes.c_short(fields.data).value if fields.flags & 0x0400 else 0
                                event = {"type": "mouse", "t": (time.monotonic_ns() - started) / 1e9,
                                         "dx": raw.mouse.dx, "dy": raw.mouse.dy,
                                         "buttons": fields.flags, "wheel": wheel}
                                if event["dx"] or event["dy"] or event["buttons"] or event["wheel"]:
                                    output.write(json.dumps(event, separators=(",", ":")) + "\n")
                        except Exception as exc:
                            errors.put(exc)
                            user32.PostQuitMessage(1)
                        return user32.DefWindowProcW(hwnd, message, wparam, lparam)
                    if message == 0x0010:  # WM_CLOSE
                        user32.DestroyWindow(hwnd)
                        return 0
                    if message == 0x0002:  # WM_DESTROY
                        user32.PostQuitMessage(0)
                        return 0
                    return user32.DefWindowProcW(hwnd, message, wparam, lparam)

                instance = kernel32.GetModuleHandleW(None)
                name = "RaspiControlMouseRecorder"
                window_class = WndClass()
                window_class.lpfnWndProc = callback
                window_class.hInstance = instance
                window_class.lpszClassName = name
                if not user32.RegisterClassW(ctypes.byref(window_class)):
                    raise ctypes.WinError(ctypes.get_last_error())
                hwnd = user32.CreateWindowExW(0, name, name, 0, 0, 0, 0, 0,
                                              None, None, instance, None)
                if not hwnd:
                    raise ctypes.WinError(ctypes.get_last_error())
                state["window"] = hwnd
                device = RawInputDevice(1, 2, 0x00000100, hwnd)  # mouse, INPUTSINK
                if not user32.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device)):
                    raise ctypes.WinError(ctypes.get_last_error())
                ready.set()
                message = wintypes.MSG()
                while True:
                    result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
                    if result == -1:
                        raise ctypes.WinError(ctypes.get_last_error())
                    if result == 0:
                        break
                    user32.DispatchMessageW(ctypes.byref(message))
            except Exception as exc:
                errors.put(exc)
            finally:
                ready.set()

        thread = threading.Thread(target=worker, name="mouse-recorder", daemon=True)
        thread.start()
        ready.wait()
        try:
            if not errors.empty():
                raise errors.get()
            print("Recording mouse input to %s. Press Enter or Ctrl+C to stop." % os.path.abspath(path),
                  flush=True)
            try:
                while thread.is_alive():
                    if msvcrt.kbhit() and msvcrt.getwch() in ("\r", "\n"):
                        break
                    time.sleep(0.1)
            except KeyboardInterrupt:
                pass
        finally:
            stop_error = None
            if thread.is_alive() and state["window"]:
                if not user32.PostMessageW(state["window"], 0x0010, 0, 0):
                    stop_error = ctypes.WinError(ctypes.get_last_error())
                    user32.PostThreadMessageW(thread.native_id, 0x0012, 0, 0)
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("The recorder did not stop cleanly.")
            if stop_error:
                raise stop_error
        if not errors.empty():
            raise errors.get()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", help="New local JSONL file; existing files are not overwritten")
    args = parser.parse_args()
    try:
        record_windows(args.output)
    except (OSError, RuntimeError) as exc:
        print("Recording failed: %s" % exc, file=sys.stderr)
        return 1
    print("Recording stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
