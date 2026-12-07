"""Render this synthetic test process's own NSView, never another app or screen.

No screen-recording permission or custody access is needed. This helper is only
imported by opt-in macOS native tests, never by the installed application.
"""
import ctypes as C
import platform
from pathlib import Path


class Point(C.Structure):
    _fields_ = [('x', C.c_double), ('y', C.c_double)]


class Size(C.Structure):
    _fields_ = [('width', C.c_double), ('height', C.c_double)]


class Rect(C.Structure):
    _fields_ = [('origin', Point), ('size', Size)]


objc = C.CDLL('/usr/lib/libobjc.A.dylib')
objc.objc_getClass.restype = C.c_void_p
objc.objc_getClass.argtypes = [C.c_char_p]
objc.sel_registerName.restype = C.c_void_p
objc.sel_registerName.argtypes = [C.c_char_p]


def send(result, obj, selector, *args):
    types = [kind for kind, _value in args]
    values = [value for _kind, value in args]
    selector = objc.sel_registerName(selector.encode())
    if result is Rect and platform.machine() == 'x86_64':
        # Intel's ABI returns this large structure through a caller-owned buffer.
        bounds = Rect()
        function = C.CFUNCTYPE(None, C.POINTER(Rect), C.c_void_p, C.c_void_p, *types)(
            C.cast(objc.objc_msgSend_stret, C.c_void_p).value)
        function(C.byref(bounds), obj, selector, *values)
        return bounds
    function = C.CFUNCTYPE(result, C.c_void_p, C.c_void_p, *types)(
        C.cast(objc.objc_msgSend, C.c_void_p).value)
    return function(obj, selector, *values)


def capture(title, path=None):
    if not title.startswith('Synthetic'):
        raise ValueError('Only explicitly synthetic test windows may be rendered')
    app = send(C.c_void_p, objc.objc_getClass(b'NSApplication'), 'sharedApplication')
    windows = send(C.c_void_p, app, 'windows')
    for index in range(send(C.c_ulong, windows, 'count')):
        window = send(C.c_void_p, windows, 'objectAtIndex:', (C.c_ulong, index))
        text = send(C.c_void_p, window, 'title')
        if send(C.c_char_p, text, 'UTF8String').decode() != title:
            continue
        view = send(C.c_void_p, window, 'contentView')
        bounds = send(Rect, view, 'bounds')
        rep = send(C.c_void_p, view, 'bitmapImageRepForCachingDisplayInRect:', (Rect, bounds))
        if not rep:
            raise RuntimeError('Synthetic view has no bitmap representation')
        send(None, view, 'cacheDisplayInRect:toBitmapImageRep:', (Rect, bounds), (C.c_void_p, rep))
        data = send(C.c_void_p, rep, 'representationUsingType:properties:', (C.c_ulong, 4), (C.c_void_p, 0))
        if not data:
            raise RuntimeError('No rendered PNG returned')
        if path is not None:
            raw = send(C.c_void_p, data, 'bytes')
            length = send(C.c_ulong, data, 'length')
            Path(path).write_bytes(C.string_at(raw, length))
        pixels = send(C.c_void_p, rep, 'bitmapData')
        stride = send(C.c_long, rep, 'bytesPerRow')
        height = send(C.c_long, rep, 'pixelsHigh')
        return C.string_at(pixels, stride * height)
    raise RuntimeError('Synthetic process window not found')


def capture_root(root, path=None):
    """Invalidate every test widget so the bitmap includes unchanged siblings."""
    def expose(widget):
        if widget.winfo_ismapped():
            widget.event_generate('<Expose>')
        for child in widget.winfo_children():
            expose(child)
    expose(root)
    root.update_idletasks()
    return capture(root.title(), path)
