"""
Windows power request helpers for preventing idle sleep during Salt execution.

Uses the ``kernel32.dll`` Power Request API (``PowerCreateRequest``,
``PowerSetRequest``, ``PowerClearRequest``, and ``CloseHandle``) via ``ctypes``
so requests appear in ``powercfg /requests``, are scoped per handle for safe
concurrency (both multiprocessing and threading), and are automatically
released by Windows if the process exits unexpectedly.

.. versionadded:: 3008.7
"""

import contextlib
import ctypes
import logging
import sys

import salt.utils.platform

log = logging.getLogger(__name__)

__virtualname__ = "win_power"

POWER_REQUEST_CONTEXT_VERSION = 0
POWER_REQUEST_CONTEXT_SIMPLE_STRING = 0x00000001

POWER_REQUEST_DISPLAY_REQUIRED = 0
POWER_REQUEST_SYSTEM_REQUIRED = 1
POWER_REQUEST_AWAY_MODE_REQUIRED = 2
POWER_REQUEST_EXECUTION_REQUIRED = 3

DEFAULT_REQUEST_TYPES = (
    POWER_REQUEST_SYSTEM_REQUIRED,
    POWER_REQUEST_EXECUTION_REQUIRED,
)

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_kernel32 = None


class _ReasonContextDetailed(ctypes.Structure):
    _fields_ = (
        ("LocalizedReasonModule", ctypes.c_void_p),
        ("LocalizedReasonId", ctypes.c_uint32),
        ("ReasonStringCount", ctypes.c_uint32),
        ("ReasonStrings", ctypes.POINTER(ctypes.c_wchar_p)),
    )


class _ReasonContextUnion(ctypes.Union):
    _fields_ = (
        ("Detailed", _ReasonContextDetailed),
        ("SimpleReasonString", ctypes.c_wchar_p),
    )


class _REASON_CONTEXT(ctypes.Structure):
    _fields_ = (
        ("Version", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
        ("Reason", _ReasonContextUnion),
    )


def __virtual__():
    """
    Only load on Windows systems.
    """
    if not salt.utils.platform.is_windows():
        return False, "win_power: only supported on Windows"
    return __virtualname__


def _last_error():
    """
    Return the last Win32 error recorded by ``ctypes``, or ``0`` on non-Windows.
    """
    if hasattr(ctypes, "get_last_error"):
        return ctypes.get_last_error()
    return 0


def _get_kernel32():
    """
    Return a private ``kernel32`` WinDLL instance with configured signatures.
    """
    global _kernel32  # pylint: disable=global-statement
    if _kernel32 is None:
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.PowerCreateRequest.argtypes = [ctypes.POINTER(_REASON_CONTEXT)]
        dll.PowerCreateRequest.restype = ctypes.c_void_p
        dll.PowerSetRequest.argtypes = [ctypes.c_void_p, ctypes.c_int]
        dll.PowerSetRequest.restype = ctypes.c_int
        dll.PowerClearRequest.argtypes = [ctypes.c_void_p, ctypes.c_int]
        dll.PowerClearRequest.restype = ctypes.c_int
        dll.CloseHandle.argtypes = [ctypes.c_void_p]
        dll.CloseHandle.restype = ctypes.c_int
        _kernel32 = dll
    return _kernel32


@contextlib.contextmanager
def prevent_sleep(reason="Salt minion job", request_types=DEFAULT_REQUEST_TYPES):
    """
    Hold a Windows power request for the duration of the context block.

    Fails open on any Win32 API error so Salt jobs are never aborted if a
    power request cannot be created, set, cleared, or closed.

    Args:
        reason (str): Human-readable reason shown by ``powercfg /requests``.
        request_types (tuple): ``POWER_REQUEST_TYPE`` values to set on the
            request handle. Defaults to ``(POWER_REQUEST_SYSTEM_REQUIRED,
            POWER_REQUEST_EXECUTION_REQUIRED)``.
    """
    if sys.platform != "win32":
        yield
        return

    handle = None
    active_requests = []
    kernel32 = None
    try:
        kernel32 = _get_kernel32()
        reason_buf = ctypes.c_wchar_p(str(reason))
        context = _REASON_CONTEXT()
        context.Version = POWER_REQUEST_CONTEXT_VERSION
        context.Flags = POWER_REQUEST_CONTEXT_SIMPLE_STRING
        context.Reason.SimpleReasonString = reason_buf

        handle = kernel32.PowerCreateRequest(ctypes.byref(context))
        if not handle or handle == INVALID_HANDLE_VALUE:
            log.warning(
                "Failed to create Windows power request for '%s' (error %s)",
                reason,
                _last_error(),
            )
            handle = None
        else:
            for req_type in request_types:
                if kernel32.PowerSetRequest(handle, req_type):
                    active_requests.append(req_type)
                else:
                    log.debug(
                        "Failed to set Windows power request type %s for '%s' (error %s)",
                        req_type,
                        reason,
                        _last_error(),
                    )
    except OSError as exc:
        log.warning("Unable to acquire Windows power request for '%s': %s", reason, exc)

    try:
        yield
    finally:
        if handle is not None and kernel32 is not None:
            for req_type in active_requests:
                try:
                    if not kernel32.PowerClearRequest(handle, req_type):
                        log.warning(
                            "Failed to clear Windows power request type %s for '%s' (error %s)",
                            req_type,
                            reason,
                            _last_error(),
                        )
                except OSError as exc:
                    log.warning(
                        "Error clearing Windows power request type %s for '%s': %s",
                        req_type,
                        reason,
                        exc,
                    )
            try:
                if not kernel32.CloseHandle(handle):
                    log.warning(
                        "Failed to close Windows power request handle for '%s' (error %s)",
                        reason,
                        _last_error(),
                    )
            except OSError as exc:
                log.warning(
                    "Error closing Windows power request handle for '%s': %s",
                    reason,
                    exc,
                )
