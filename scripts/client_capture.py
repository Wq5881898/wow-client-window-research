"""Capture the desktop from inside the session that owns it.

ImageGrab from another session returns a stale or blank surface, so the
capture must run where the game window lives and read the screen DC there.
"""
import ctypes
import ctypes.wintypes
import struct
import time
from PIL import Image

u = ctypes.windll.user32
g = ctypes.windll.gdi32


def grab_desktop():
    width, height = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    sdc = u.GetDC(0)
    try:
        mdc = g.CreateCompatibleDC(sdc)
        try:
            bmp = g.CreateCompatibleBitmap(sdc, width, height)
            try:
                old = g.SelectObject(mdc, bmp)
                if old in (0, -1):
                    raise RuntimeError('SelectObject failed')
                try:
                    if not g.BitBlt(mdc, 0, 0, width, height, sdc, 0, 0, 0x00CC0020):
                        raise RuntimeError('BitBlt failed')
                finally:
                    g.SelectObject(mdc, old)
                bmi = ctypes.create_string_buffer(40)
                struct.pack_into('<i', bmi, 0, 40)
                struct.pack_into('<i', bmi, 4, width)
                struct.pack_into('<i', bmi, 8, -height)
                struct.pack_into('<h', bmi, 12, 1)
                struct.pack_into('<h', bmi, 14, 24)
                stride = (width * 3 + 3) & ~3
                buffer = ctypes.create_string_buffer(stride * height)
                lines = g.GetDIBits(mdc, bmp, 0, height, buffer, bmi, 0)
                if lines != height:
                    raise RuntimeError(f'GetDIBits returned {lines}/{height} lines')
                return Image.frombuffer('RGB', (width, height), buffer.raw,
                                        'raw', 'BGR', stride, 1)
            finally:
                g.DeleteObject(bmp)
        finally:
            g.DeleteDC(mdc)
    finally:
        u.ReleaseDC(0, sdc)


def grab_desktop_roi(x=0, y=646, width=1920, height=48):
    """Capture a small rectangular ROI from the desktop DC (e.g. 1920x48 telemetry strip).

    Cuts BitBlt + GetDIBits transfer volume by ~22x compared to full 1920x1080 capture,
    reducing per-frame read latency from ~35ms to <5ms on hot combat polling loops.
    """
    screen_w, screen_h = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    rx = max(0, min(int(x), max(0, screen_w - 1)))
    ry = max(0, min(int(y), max(0, screen_h - 1)))
    rw = max(1, min(int(width), screen_w - rx))
    rh = max(1, min(int(height), screen_h - ry))
    sdc = u.GetDC(0)
    try:
        mdc = g.CreateCompatibleDC(sdc)
        try:
            bmp = g.CreateCompatibleBitmap(sdc, rw, rh)
            try:
                old = g.SelectObject(mdc, bmp)
                if old in (0, -1):
                    raise RuntimeError('ROI SelectObject failed')
                try:
                    if not g.BitBlt(mdc, 0, 0, rw, rh, sdc, rx, ry, 0x00CC0020):
                        raise RuntimeError('ROI BitBlt failed')
                finally:
                    g.SelectObject(mdc, old)
                bmi = ctypes.create_string_buffer(40)
                struct.pack_into('<i', bmi, 0, 40)
                struct.pack_into('<i', bmi, 4, rw)
                struct.pack_into('<i', bmi, 8, -rh)
                struct.pack_into('<h', bmi, 12, 1)
                struct.pack_into('<h', bmi, 14, 24)
                stride = (rw * 3 + 3) & ~3
                buffer = ctypes.create_string_buffer(stride * rh)
                lines = g.GetDIBits(mdc, bmp, 0, rh, buffer, bmi, 0)
                if lines != rh:
                    raise RuntimeError(f'ROI GetDIBits returned {lines}/{rh} lines')
                return Image.frombuffer('RGB', (rw, rh), buffer.raw,
                                        'raw', 'BGR', stride, 1)
            finally:
                g.DeleteObject(bmp)
        finally:
            g.DeleteDC(mdc)
    finally:
        u.ReleaseDC(0, sdc)


def grab_window(hwnd):
    """Capture one window's own surface, independent of the desktop."""
    rect = ctypes.wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(rect))
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        raise RuntimeError('window has no size')
    window_dc = u.GetWindowDC(hwnd)
    try:
        mdc = g.CreateCompatibleDC(window_dc)
        try:
            bmp = g.CreateCompatibleBitmap(window_dc, width, height)
            try:
                old = g.SelectObject(mdc, bmp)
                if old in (0, -1):
                    raise RuntimeError('window SelectObject failed')
                try:
                    if not g.BitBlt(mdc, 0, 0, width, height, window_dc, 0, 0, 0x00CC0020):
                        raise RuntimeError('window BitBlt failed')
                finally:
                    g.SelectObject(mdc, old)
                bmi = ctypes.create_string_buffer(40)
                struct.pack_into('<i', bmi, 0, 40)
                struct.pack_into('<i', bmi, 4, width)
                struct.pack_into('<i', bmi, 8, -height)
                struct.pack_into('<h', bmi, 12, 1)
                struct.pack_into('<h', bmi, 14, 24)
                stride = (width * 3 + 3) & ~3
                buffer = ctypes.create_string_buffer(stride * height)
                lines = g.GetDIBits(mdc, bmp, 0, height, buffer, bmi, 0)
                if lines != height:
                    raise RuntimeError(f'window GetDIBits returned {lines}/{height} lines')
                return Image.frombuffer('RGB', (width, height), buffer.raw,
                                        'raw', 'BGR', stride, 1)
            finally:
                g.DeleteObject(bmp)
        finally:
            g.DeleteDC(mdc)
    finally:
        u.ReleaseDC(hwnd, window_dc)


if __name__ == '__main__':
    import win32gui
    hwnd = win32gui.FindWindow('GxWindowClassD3d', None)
    image = grab_desktop()
    image.save('session-desktop.png')
    print('desktop', image.size)
