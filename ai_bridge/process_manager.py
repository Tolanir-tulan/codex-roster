"""Bounded asynchronous subprocess execution with process-tree cleanup."""
import asyncio
from contextlib import ExitStack
import ctypes
import os
import signal
import subprocess
import sys
from ctypes import wintypes

BACKGROUND_CREATION_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_LIMIT = 1024 * 1024

# The isolated interpreter cannot import the bridge. CREATE_NO_WINDOW is
# per launch, so the provider needs its own flag after the job gate opens.
_WINDOWS_BOOTSTRAP = r"""
import os, subprocess, sys
if os.read(0, 1) != b'\x01':
    sys.exit(125)
provider = subprocess.Popen(sys.argv[1:], stdin=0, creationflags=subprocess.CREATE_NO_WINDOW)
sys.exit(provider.wait())
"""


class _Job:
    def __init__(self):
        self.handle = None
        if os.name != "nt":
            return
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64), ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]
        class Io(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]
        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", Io), ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]
        self.kernel = kernel
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # Kill children when the job handle closes.
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.close()
            raise ctypes.WinError(ctypes.get_last_error())

    def assign(self, pid):
        if self.handle:
            process = self.kernel.OpenProcess(0x0100 | 0x0001, False, pid)
            if not process:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if not self.kernel.AssignProcessToJobObject(self.handle, process):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                self.kernel.CloseHandle(process)

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


async def run_process(argv, cwd, env, stdin, timeout, cancelled, progress, *, anonymous_pipes=False):
    with ExitStack() as stack:
        pipes = None
        if anonymous_pipes and os.name == "nt":
            # Proactor pipes require named-pipe access. Quota probes only
            # write the one-byte job gate, so synchronous anonymous pipes
            # suffice, with blocking reads moved off the event loop.
            if stdin is not None:
                raise ValueError("Anonymous probes cannot send input")
            def pipe():
                r, w = os.pipe()
                return (stack.enter_context(os.fdopen(r, "rb", buffering=0)),
                        stack.enter_context(os.fdopen(w, "wb", buffering=0)))
            pipes = pipe(), pipe(), pipe()
        return await _run_process(argv, cwd, env, stdin, timeout, cancelled, progress, pipes)


async def _run_process(argv, cwd, env, stdin, timeout, cancelled, progress, pipes):
    job = _Job()
    proc = None
    try:
        # The Windows bootstrap cannot launch the provider until it is inside the job.
        command = argv
        if os.name == "nt":
            # A Windows venv executable is a launcher and may spawn its interpreter
            # before assignment. Gate the native interpreter itself.
            command = [sys._base_executable, "-I", "-S", "-c", _WINDOWS_BOOTSTRAP, *argv]
        input_pipe = asyncio.subprocess.PIPE if stdin is not None or os.name == "nt" else asyncio.subprocess.DEVNULL
        output_pipe = error_pipe = asyncio.subprocess.PIPE
        if pipes:
            (input_pipe, gate), (stdout, output_pipe), (stderr, error_pipe) = pipes
        proc = await asyncio.create_subprocess_exec(*command, cwd=str(cwd), env=env, stdin=input_pipe,
            stdout=output_pipe, stderr=error_pipe, start_new_session=os.name != "nt",
            creationflags=BACKGROUND_CREATION_FLAGS)
        if pipes:
            input_pipe.close()
            output_pipe.close()
            error_pipe.close()
        else:
            stdout, stderr = proc.stdout, proc.stderr
        try:
            job.assign(proc.pid)
        except BaseException:
            proc.kill()
            await proc.wait()
            raise
        async def read(stream):
            data = bytearray()
            head = _LIMIT // 32
            while True:
                chunk = await asyncio.to_thread(stream.read, 8192) if pipes else await stream.read(8192)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > _LIMIT:
                    # Keep initial session metadata and terminal events on long runs.
                    del data[head:head + len(data) - _LIMIT]
                    data[head - 1] = 10
                progress(chunk.decode("utf-8", errors="replace"))
            return data.decode("utf-8", errors="replace")
        readers = [asyncio.create_task(read(stdout)), asyncio.create_task(read(stderr))]
        async def write():
            if pipes:
                with gate:
                    gate.write(b"\x01")
            elif stdin is not None or os.name == "nt":
                try:
                    proc.stdin.write((b"\x01" if os.name == "nt" else b"") + (stdin or b""))
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    proc.stdin.close()
        writer = asyncio.create_task(write())
        deadline = asyncio.get_running_loop().time() + timeout
        state = "completed"
        while proc.returncode is None:
            if await cancelled():
                state = "cancelled"
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                state = "timed_out"
                break
            try:
                await asyncio.wait_for(proc.wait(), min(0.1, remaining))
            except asyncio.TimeoutError:
                pass
        if state != "completed":
            if os.name == "nt":
                job.close()
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await proc.wait()
        # Descendants can retain pipes after their parent exits.
        if os.name == "nt":
            job.close()
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await writer
        stdout, stderr = await asyncio.gather(*readers)
        return stdout, stderr, proc.returncode, state
    finally:
        if proc and proc.returncode is None:
            if os.name == "nt":
                job.close()
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await proc.wait()
        job.close()
