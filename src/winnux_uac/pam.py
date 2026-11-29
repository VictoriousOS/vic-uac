"""Minimal ctypes binding to libpam, used by the root daemon to check passwords."""

import ctypes
import ctypes.util

PAM_PROMPT_ECHO_OFF = 1
PAM_PROMPT_ECHO_ON = 2
PAM_SUCCESS = 0

_libpam = ctypes.CDLL(ctypes.util.find_library("pam") or "libpam.so.0")
_libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")


class _PamHandle(ctypes.Structure):
    _fields_ = [("handle", ctypes.c_void_p)]


class _PamMessage(ctypes.Structure):
    _fields_ = [("msg_style", ctypes.c_int), ("msg", ctypes.c_char_p)]


class _PamResponse(ctypes.Structure):
    # resp is malloc()ed by us and free()d by libpam, so keep it a raw pointer.
    _fields_ = [("resp", ctypes.c_void_p), ("resp_retcode", ctypes.c_int)]


_CONV_FUNC = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_int,
    ctypes.POINTER(ctypes.POINTER(_PamMessage)),
    ctypes.POINTER(ctypes.POINTER(_PamResponse)),
    ctypes.c_void_p,
)


class _PamConv(ctypes.Structure):
    _fields_ = [("conv", _CONV_FUNC), ("appdata_ptr", ctypes.c_void_p)]


_calloc = _libc.calloc
_calloc.restype = ctypes.c_void_p
_calloc.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
_strdup = _libc.strdup
_strdup.restype = ctypes.c_void_p
_strdup.argtypes = [ctypes.c_char_p]

_pam_start = _libpam.pam_start
_pam_start.restype = ctypes.c_int
_pam_start.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.POINTER(_PamConv),
                       ctypes.POINTER(_PamHandle)]
_pam_authenticate = _libpam.pam_authenticate
_pam_authenticate.restype = ctypes.c_int
_pam_authenticate.argtypes = [_PamHandle, ctypes.c_int]
_pam_acct_mgmt = _libpam.pam_acct_mgmt
_pam_acct_mgmt.restype = ctypes.c_int
_pam_acct_mgmt.argtypes = [_PamHandle, ctypes.c_int]
_pam_end = _libpam.pam_end
_pam_end.restype = ctypes.c_int
_pam_end.argtypes = [_PamHandle, ctypes.c_int]
_pam_strerror = _libpam.pam_strerror
_pam_strerror.restype = ctypes.c_char_p
_pam_strerror.argtypes = [_PamHandle, ctypes.c_int]


def authenticate(username, password, service="winnux-uac"):
    """Return (ok, message). Uses /etc/pam.d/<service>."""
    user_b = username.encode()
    pass_b = password.encode()

    @_CONV_FUNC
    def conv(n, msgs, resp, _appdata):
        addr = _calloc(n, ctypes.sizeof(_PamResponse))
        if not addr:
            return 5  # PAM_BUF_ERR
        responses = ctypes.cast(addr, ctypes.POINTER(_PamResponse))
        resp[0] = responses
        for i in range(n):
            style = msgs[i].contents.msg_style
            if style == PAM_PROMPT_ECHO_OFF:
                responses[i].resp = _strdup(pass_b)
            elif style == PAM_PROMPT_ECHO_ON:
                responses[i].resp = _strdup(user_b)
            responses[i].resp_retcode = 0
        return PAM_SUCCESS

    handle = _PamHandle()
    pconv = _PamConv(conv, None)
    rc = _pam_start(service.encode(), user_b, ctypes.byref(pconv), ctypes.byref(handle))
    if rc != PAM_SUCCESS:
        return False, "PAM could not start (%d)" % rc
    try:
        rc = _pam_authenticate(handle, 0)
        if rc == PAM_SUCCESS:
            rc = _pam_acct_mgmt(handle, 0)
        if rc == PAM_SUCCESS:
            return True, ""
        msg = _pam_strerror(handle, rc)
        return False, msg.decode(errors="replace") if msg else "Authentication failed"
    finally:
        _pam_end(handle, rc)
