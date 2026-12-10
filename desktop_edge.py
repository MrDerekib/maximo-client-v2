"""Experimental Windows background Edge service on a private Win32 desktop.

Only the driver process moves; Selenium and all business logic remain in MD.
No input desktop switching, fingerprint changes, or operation retries.
"""
import ctypes
from ctypes import wintypes as W
import os
import subprocess
from uuid import uuid4

from selenium.webdriver.edge.service import Service


class StartupInfo(ctypes.Structure):
    _fields_ = [('cb', W.DWORD), ('reserved', W.LPWSTR), ('desktop', W.LPWSTR),
                ('title', W.LPWSTR), ('x', W.DWORD), ('y', W.DWORD),
                ('width', W.DWORD), ('height', W.DWORD), ('chars_x', W.DWORD),
                ('chars_y', W.DWORD), ('fill', W.DWORD), ('flags', W.DWORD),
                ('show', W.WORD), ('reserved_size', W.WORD),
                ('reserved_ptr', ctypes.c_void_p), ('stdin', W.HANDLE),
                ('stdout', W.HANDLE), ('stderr', W.HANDLE)]


class ProcessInfo(ctypes.Structure):
    _fields_ = [('process', W.HANDLE), ('thread', W.HANDLE),
                ('pid', W.DWORD), ('tid', W.DWORD)]


class JobLimits(ctypes.Structure):
    _fields_ = [('process_time', ctypes.c_longlong), ('job_time', ctypes.c_longlong),
                ('flags', W.DWORD), ('min_working_set', ctypes.c_size_t),
                ('max_working_set', ctypes.c_size_t), ('active_processes', W.DWORD),
                ('affinity', ctypes.c_size_t), ('priority', W.DWORD),
                ('scheduling', W.DWORD)]


class ExtendedJobLimits(ctypes.Structure):
    _fields_ = [('basic', JobLimits), ('io_counters', ctypes.c_ulonglong * 6),
                ('process_memory', ctypes.c_size_t), ('job_memory', ctypes.c_size_t),
                ('peak_process_memory', ctypes.c_size_t), ('peak_job_memory', ctypes.c_size_t)]


class DesktopProcess:
    """Minimal Popen interface for Selenium; owns its desktop and process tree."""
    stdin = stdout = stderr = None

    def __init__(self, command, env):
        if os.name != 'nt':
            raise RuntimeError('El escritorio separado requiere Windows.')
        self.command = command
        self.handle = self.job = self.desktop = None
        self.returncode = None
        self.k = ctypes.WinDLL('kernel32', use_last_error=True)
        self.u = ctypes.WinDLL('user32', use_last_error=True)
        signatures = [
            (self.u, 'CreateDesktopW', [W.LPCWSTR, W.LPCWSTR, ctypes.c_void_p, W.DWORD, W.DWORD, ctypes.c_void_p], W.HANDLE),
            (self.u, 'CloseDesktop', [W.HANDLE], W.BOOL),
            (self.k, 'CreateJobObjectW', [ctypes.c_void_p, W.LPCWSTR], W.HANDLE),
            (self.k, 'SetInformationJobObject', [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD], W.BOOL),
            (self.k, 'AssignProcessToJobObject', [W.HANDLE, W.HANDLE], W.BOOL),
            (self.k, 'CreateProcessW', [W.LPCWSTR, W.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, W.BOOL, W.DWORD, ctypes.c_void_p, W.LPCWSTR, ctypes.POINTER(StartupInfo), ctypes.POINTER(ProcessInfo)], W.BOOL),
            (self.k, 'ResumeThread', [W.HANDLE], W.DWORD),
            (self.k, 'WaitForSingleObject', [W.HANDLE, W.DWORD], W.DWORD),
            (self.k, 'GetExitCodeProcess', [W.HANDLE, ctypes.POINTER(W.DWORD)], W.BOOL),
            (self.k, 'TerminateProcess', [W.HANDLE, W.UINT], W.BOOL),
            (self.k, 'CloseHandle', [W.HANDLE], W.BOOL),
        ]
        for dll, name, args, restype in signatures:
            fn = getattr(dll, name)
            fn.argtypes, fn.restype = args, restype
        info = ProcessInfo()
        try:
            self.desktop_name = 'MD-Background-' + uuid4().hex
            self.desktop = self.u.CreateDesktopW(self.desktop_name, None, None, 0, 0x01FF, None)
            self._check(self.desktop)
            self.job = self.k.CreateJobObjectW(None, None)
            self._check(self.job)
            limits = ExtendedJobLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            self._check(self.k.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
            startup = StartupInfo()
            startup.cb = ctypes.sizeof(startup)
            startup.desktop = 'winsta0\\' + self.desktop_name
            cmd = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
            environment = ctypes.create_unicode_buffer('\0'.join(f'{k}={v}' for k, v in sorted(env.items(), key=lambda item: item[0].upper())) + '\0\0')
            # Start suspended: assign the job before the driver can spawn Edge.
            self._check(self.k.CreateProcessW(None, cmd, None, None, False,
                        0x08000000 | 0x00000400 | 0x00000004, environment, None,
                        ctypes.byref(startup), ctypes.byref(info)))
            self.handle, self.pid = info.process, info.pid
            self._check(self.k.AssignProcessToJobObject(self.job, self.handle))
            if self.k.ResumeThread(info.thread) == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception:
            if self.handle:
                self.k.TerminateProcess(self.handle, 1)
            self.close()
            raise
        finally:
            if info.thread:
                self.k.CloseHandle(info.thread)

    @staticmethod
    def _check(ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    def poll(self):
        if self.handle and self.returncode is None:
            state = self.k.WaitForSingleObject(self.handle, 0)
            if state == 0:
                code = W.DWORD()
                self._check(self.k.GetExitCodeProcess(self.handle, ctypes.byref(code)))
                self.returncode = code.value
            elif state == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
        return self.returncode

    def wait(self, timeout=None):
        if self.handle:
            state = self.k.WaitForSingleObject(self.handle, 0xFFFFFFFF if timeout is None else int(timeout * 1000))
            if state == 258:
                raise subprocess.TimeoutExpired(self.command, timeout)
            if state == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
        return self.poll()

    def terminate(self):
        if self.handle and self.poll() is None:
            self._check(self.k.TerminateProcess(self.handle, 1))

    kill = terminate

    def close(self):
        # Closing the job also terminates surviving Edge descendants, including
        # after a failed session creation. Handles are never inherited.
        if self.job:
            self.k.CloseHandle(self.job)
            self.job = None
        if self.handle:
            self.k.WaitForSingleObject(self.handle, 5000)
            self.poll()
            self.k.CloseHandle(self.handle)
            self.handle = None
        if self.returncode is None:
            self.returncode = 1
        if self.desktop:
            self.u.CloseDesktop(self.desktop)
            self.desktop = None


class DesktopEdgeService(Service):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.process = None

    def _start_process(self, path):
        self.process = DesktopProcess([path, *self.command_line_args()], self.env)

    def stop(self):
        try:
            super().stop()
        finally:
            if self.process is not None:
                self.process.close()
