"""04.58: Windows 10+ atomic child Job membership, no unsupervised launch.

Ported from openclaw@c074824a2
src/process/supervisor/service-child-windows-job-native.ts:
createWindowsJobBindings/createProcessAttributeList, with changes: one SSH
process, no inherited handles or output pipes, fail closed on unsupported APIs.
"""
import ctypes as C
from ctypes import wintypes as W
import subprocess


class _Basic(C.Structure):
    _fields_ = [('process_time', C.c_longlong), ('job_time', C.c_longlong),
        ('flags', W.DWORD), ('minimum', C.c_size_t), ('maximum', C.c_size_t),
        ('active', W.DWORD), ('affinity', C.c_size_t), ('priority', W.DWORD), ('scheduling', W.DWORD)]


class _Limits(C.Structure):
    _fields_ = [('basic', _Basic), ('io', C.c_ulonglong * 6),
        ('process_memory', C.c_size_t), ('job_memory', C.c_size_t),
        ('peak_process', C.c_size_t), ('peak_job', C.c_size_t)]


class _Startup(C.Structure):
    _fields_ = [('cb', W.DWORD), ('reserved', W.LPWSTR), ('desktop', W.LPWSTR),
        ('title', W.LPWSTR), ('x', W.DWORD), ('y', W.DWORD), ('sx', W.DWORD),
        ('sy', W.DWORD), ('cx', W.DWORD), ('cy', W.DWORD), ('fill', W.DWORD),
        ('flags', W.DWORD), ('show', W.WORD), ('reserved_size', W.WORD),
        ('reserved_bytes', C.c_void_p), ('stdin', W.HANDLE), ('stdout', W.HANDLE), ('stderr', W.HANDLE)]


class _Extended(C.Structure):
    _fields_ = [('startup', _Startup), ('attributes', C.c_void_p)]


class _Process(C.Structure):
    _fields_ = [('process', W.HANDLE), ('thread', W.HANDLE), ('pid', W.DWORD), ('tid', W.DWORD)]


def _api():
    api = C.WinDLL('kernel32', use_last_error=True)
    signatures = {
        'CreateJobObjectW': (W.HANDLE, (C.c_void_p, W.LPCWSTR)),
        'SetInformationJobObject': (W.BOOL, (W.HANDLE, C.c_int, C.c_void_p, W.DWORD)),
        'InitializeProcThreadAttributeList': (W.BOOL, (C.c_void_p, W.DWORD, W.DWORD, C.POINTER(C.c_size_t))),
        'UpdateProcThreadAttribute': (W.BOOL, (C.c_void_p, W.DWORD, C.c_size_t, C.c_void_p, C.c_size_t, C.c_void_p, C.c_void_p)),
        'DeleteProcThreadAttributeList': (None, (C.c_void_p,)),
        'CreateProcessW': (W.BOOL, (W.LPCWSTR, W.LPWSTR, C.c_void_p, C.c_void_p, W.BOOL,
            W.DWORD, C.c_void_p, W.LPCWSTR, C.POINTER(_Extended), C.POINTER(_Process))),
        'GetExitCodeProcess': (W.BOOL, (W.HANDLE, C.POINTER(W.DWORD))),
        'WaitForSingleObject': (W.DWORD, (W.HANDLE, W.DWORD)),
        'TerminateJobObject': (W.BOOL, (W.HANDLE, W.UINT)),
        'CloseHandle': (W.BOOL, (W.HANDLE,)),
    }
    for name, (restype, argtypes) in signatures.items():
        function = getattr(api, name)
        function.restype, function.argtypes = restype, argtypes
    return api


class Child:
    def __init__(self, api, process, job):
        self.api, self.handle, self.job = api, process.process, job
        self.pid, self.returncode = process.pid, None

    def poll(self):
        if self.handle is None:
            return self.returncode
        status = self.api.WaitForSingleObject(self.handle, 0)
        if status == 258:
            return None
        if status != 0:
            raise C.WinError(C.get_last_error())
        code = W.DWORD()
        if not self.api.GetExitCodeProcess(self.handle, C.byref(code)):
            raise C.WinError(C.get_last_error())
        self.returncode = code.value
        return self.returncode

    def kill(self):
        if not self.api.TerminateJobObject(self.job, 1):
            raise C.WinError(C.get_last_error())

    def wait(self, timeout=None):
        if self.handle is None:
            return self.returncode
        milliseconds = 0xFFFFFFFF if timeout is None else min(0xFFFFFFFE, max(0, int(timeout * 1000)))
        result = self.api.WaitForSingleObject(self.handle, milliseconds)
        if result == 258:
            raise subprocess.TimeoutExpired('SSH', timeout)
        if result != 0:
            raise C.WinError(C.get_last_error())
        return self.poll()

    def close(self):
        if self.job:
            self.api.CloseHandle(self.job)
            self.job = None
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None

    def __del__(self):
        self.close()


def spawn(argv, *, env, **unused):
    api = _api()
    job = api.CreateJobObjectW(None, None)  # unnamed, non-inheritable, host owns last handle
    if not job:
        raise C.WinError(C.get_last_error())
    attributes, initialized, process = None, False, _Process()
    try:
        limits = _Limits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no breakaway
        if not api.SetInformationJobObject(job, 9, C.byref(limits), C.sizeof(limits)):
            raise C.WinError(C.get_last_error())
        size = C.c_size_t()
        api.InitializeProcThreadAttributeList(None, 1, 0, C.byref(size))
        attributes = C.create_string_buffer(size.value)
        if not api.InitializeProcThreadAttributeList(attributes, 1, 0, C.byref(size)):
            raise C.WinError(C.get_last_error())
        initialized = True
        jobs = (W.HANDLE * 1)(job)
        if not api.UpdateProcThreadAttribute(attributes, 0, 0x2000D, jobs, C.sizeof(jobs), None, None):
            raise C.WinError(C.get_last_error())
        startup = _Extended()
        startup.startup.cb = C.sizeof(startup)
        startup.attributes = C.cast(attributes, C.c_void_p)
        command = C.create_unicode_buffer(subprocess.list2cmdline(argv))
        environment = C.create_unicode_buffer('\0'.join(k+'='+v for k,v in sorted(env.items()))+'\0\0')
        # Atomic JOB_LIST membership precedes the first instruction. There is no
        # suspended-but-unassigned child if the host dies inside CreateProcessW.
        if not api.CreateProcessW(argv[0], command, None, None, False,
                0x08080400, environment, None, C.byref(startup), C.byref(process)):
            raise C.WinError(C.get_last_error())  # NO_WINDOW | EXTENDED_STARTUPINFO | UNICODE_ENV
        api.CloseHandle(process.thread)
        child = Child(api, process, job)
        job = None
        return child
    finally:
        if initialized:
            api.DeleteProcThreadAttributeList(attributes)
        if job:
            api.CloseHandle(job)
