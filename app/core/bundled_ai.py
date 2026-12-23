"""Windows CPU edition. Own exactly one loopback service and its process tree."""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time

from . import config

MODEL = "qwen2.5:7b-instruct"
VERSION = "0.30.6"
MANIFEST = "models/manifests/registry.ollama.ai/library/qwen2.5/7b-instruct"


# Only the Standard builder creates this marker in its staged app.
STANDARD = Path(__file__).with_name("standard.json").is_file()
if STANDARD:
    MODEL = "lfm3:q5"
    VERSION = "0.40.25"
    MANIFEST = "models/manifests-v2/ollama.com/library/lfm3/q5"


def want_builtin():
    mode = config.get_str("AI", "provider", "auto").strip().lower()
    if mode == "builtin":
        return True
    return (mode == "auto" and config.get_bool("AI", "ollama_autostart", True)
            and not config.get_str("AI", "ollama_chat_model", "").strip()
            and not config.get_str("AI", "api_key", "").strip()
            and config.get_str("AI", "embedding_source", "local_onnx") == "local_onnx"
            and config.get_str("AI", "ollama_host", "http://127.0.0.1:11434")
            .rstrip("/") == "http://127.0.0.1:11434")


def discover(root):
    return Builtin(root) if root.is_dir() and (root / "runner").is_dir() else None


def environment(root, profile, port):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE",
                                     "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS")
           if k in os.environ}
    env.update({k: str(profile) for k in ("TEMP", "TMP", "HOME", "USERPROFILE")})
    env.update(PATH=os.pathsep.join([str(root / "runner"), str(root / "runner/lib/ollama"),
                                    os.path.join(env.get("SYSTEMROOT", "C:\\Windows"), "System32")]),
               OLLAMA_HOST=f"127.0.0.1:{port}", OLLAMA_MODELS=(str(root.resolve() / "models") if STANDARD else os.path.join("..", "models")),
               OLLAMA_NO_CLOUD="1", OLLAMA_NOPRUNE="1", OLLAMA_NUM_PARALLEL="1",
               OLLAMA_KEEP_ALIVE="15m", CUDA_VISIBLE_DEVICES="-1", OLLAMA_VULKAN="0",
               OLLAMA_CONTEXT_LENGTH="4096", OLLAMA_MAX_LOADED_MODELS="1")
    return env


def _drain_job(kernel, job):
    """Wait for all private children, not just the Ollama CLI, before removing their profile."""
    if not kernel.TerminateJobObject(job, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION, ActiveProcesses at byte 40.
    info = ctypes.create_string_buffer(48)
    end = time.monotonic() + 10
    while kernel.QueryInformationJobObject(job, 1, info, len(info), None):
        if struct.unpack_from("I", info, 40)[0] == 0:
            return
        if time.monotonic() > end:
            raise TimeoutError("private job did not drain")
        time.sleep(.05)
    raise ctypes.WinError(ctypes.get_last_error())


def _job_members(kernel, job):
    """Capture wait-only references to this job before terminating it (Windows x64)."""
    kernel.OpenProcess.restype = ctypes.c_void_p
    # JobObjectBasicProcessIdList: two DWORDs followed by ULONG_PTR process IDs.
    capacity = 16
    while True:
        buf = ctypes.create_string_buffer(8 + 8 * capacity)
        if kernel.QueryInformationJobObject(job, 3, buf, len(buf), None):
            break
        if ctypes.get_last_error() != 234 or capacity >= 4096:  # ERROR_MORE_DATA
            raise ctypes.WinError(ctypes.get_last_error())
        capacity *= 2
    count = struct.unpack_from("I", buf, 4)[0]
    for pid in struct.unpack_from(f"{count}Q", buf, 8):
        raw = kernel.OpenProcess(0x00101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not raw:
            if ctypes.get_last_error() == 87:  # exited between snapshot and open
                continue
            raise ctypes.WinError(ctypes.get_last_error())
        handle = ctypes.c_void_p(raw)
        member = ctypes.c_int()
        if not kernel.IsProcessInJob(handle, job, ctypes.byref(member)):
            code = ctypes.get_last_error()
            kernel.CloseHandle(handle)
            raise ctypes.WinError(code)
        if member.value:
            yield handle
        else:
            kernel.CloseHandle(handle)  # never wait on a reused PID outside our job


def _stop_job(kernel, job):
    # The active count and exit code can update before the final process is
    # signaled. Keep handles alive until the OS has reclaimed the model mappings.
    handles = []
    deadline = time.monotonic() + 10
    try:
        try:
            handles.extend(_job_members(kernel, job))
        finally:
            _drain_job(kernel, job)
        for handle in handles:
            timeout = max(0, int(1000 * (deadline - time.monotonic())))
            result = kernel.WaitForSingleObject(handle, timeout)
            if result == 258:
                raise TimeoutError("private worker still exiting")
            if result != 0:
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        for handle in handles:
            kernel.CloseHandle(handle)


@contextlib.contextmanager
def _service(root, profile, port):
    # Windows x64 JOBOBJECT_EXTENDED_LIMIT_INFORMATION, LimitFlags at offset 16.
    # Kill only our worker tree, including llama-server, even on an abnormal parent exit.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = ctypes.c_void_p
    kernel.CreateJobObjectW.restype = handle
    job = handle(kernel.CreateJobObjectW(None, None))
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    proc = None
    assigned = False
    try:
        limits = ctypes.create_string_buffer(144)
        struct.pack_into("I", limits, 16, 0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, limits, len(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        proc = subprocess.Popen([str(root / "runner/ollama.exe"), "serve"],
                                cwd=root / "runner", env=environment(root, profile, port),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        if not kernel.AssignProcessToJobObject(job, handle(int(proc._handle))):
            raise ctypes.WinError(ctypes.get_last_error())
        assigned = True
        yield proc
    finally:
        try:
            if assigned:
                _stop_job(kernel, job)
        finally:
            kernel.CloseHandle(job)
        if proc is not None:
            if not assigned and proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)


def _local(port, path, payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=300 if payload else 2)
    try:
        conn.request("POST" if payload else "GET", path, json.dumps(payload) if payload else None,
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise OSError(f"HTTP {response.status}")
        return json.loads(response.read())
    finally:
        conn.close()


def _check(root):
    specs = json.loads(Path(__file__).with_name("offline_payload.json").read_text("utf8"))
    for key, spec in specs.items():
        p = root / key
        if p.stat().st_size != spec["size"]:
            raise ValueError("invalid size")
        # The installer verifies the entire GGUF. Avoid reading it twice on cold boot.
        if spec["size"] < 100_000_000:
            with p.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != spec["sha256"]:
                    raise ValueError("invalid hash")
    return specs[MANIFEST]["sha256"]


class Builtin:
    def __init__(self, root):
        self.root = root
        self.phase = "idle"
        self.worker = None
        self.started = self.elapsed = self.port = 0
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self.reason = ""

    def generation_failed(self):
        if self.phase == "ready":
            self.reason = "模型生成失败，请释放内存后重试。"
            self.phase = "failed"

    @property
    def host(self):
        return f"http://127.0.0.1:{self.port}"

    def snapshot(self):
        phase = self.phase
        elapsed = time.monotonic() - self.started if phase in ("starting", "loading") else self.elapsed
        return dict(active=True, phase=phase, elapsed=int(elapsed), reason=self.reason)

    def start(self):
        with self._lock:
            if self.worker and self.worker.is_alive():
                if self.phase != "failed":
                    return
                self._cancel.set()
                self.worker.join(10)
                if self.worker.is_alive():
                    return
            self.started = time.monotonic()
            self.phase, self.reason = "starting", ""
            # A late probe from an earlier instance must never publish readiness.
            self._cancel = threading.Event()
            self.worker = threading.Thread(target=self._run, name="Kavira-local-AI", daemon=True)
            self.worker.start()

    def stop(self):
        with self._lock:
            self._cancel.set()
            if self.worker:
                self.worker.join(15)
            self.phase, self.port = "idle", 0

    def _run(self):
        error = "资源缺失或损坏，请使用原完整离线包重新安装。"
        try:
            digest = _check(self.root)
            error = "无法创建运行目录，请检查安装目录写入权限。"
            # Use an ASCII path relative to the private runner cwd. No junction,
            # system profile or drive mapping, even on removable installations.
            root = self.root
            with tempfile.TemporaryDirectory(dir=root, prefix="profile-") as profile:
                error = "本地服务启动失败，请检查安全软件和可用内存。"
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                with _service(root, profile, port) as proc:
                    if not self._await_service(proc, port, digest):
                        return
                    self.port, self.phase = port, "loading"
                    error = "模型加载失败，请关闭占用内存的程序后重试。"
                    # Keep shutdown responsive even if loading the weights takes minutes.
                    warm = threading.Thread(target=self._warm, args=(port, self._cancel), daemon=True)
                    warm.start()
                    while not self._cancel.wait(.25):
                        if self.phase == "failed":
                            return
                        if proc.poll() is not None:
                            raise OSError("worker stopped")
                        if self.phase == "ready":
                            error = "本地服务已停止，请重试。"
        except Exception:
            if not self._cancel.is_set():
                self.elapsed = time.monotonic() - self.started
                self.reason, self.phase, self.port = error, "failed", 0

    def _await_service(self, proc, port, digest):
        deadline = time.monotonic() + 60
        delay = .05
        while not self._cancel.is_set():
            if time.monotonic() >= deadline or proc.poll() is not None:
                raise OSError("startup")
            try:
                version = _local(port, "/api/version")
                if version["version"] != VERSION:
                    raise ValueError("unexpected service")
                tags = _local(port, "/api/tags")["models"]
            except (OSError, http.client.HTTPException):
                self._cancel.wait(delay)
                delay = min(.5, delay * 2)
                continue
            if proc.poll() is not None or not any(
                    t["name"] == MODEL and t["digest"] == digest for t in tags):
                raise ValueError("unexpected service or model")
            return not self._cancel.is_set()
        return False

    def _warm(self, port, cancel=None):
        cancel = cancel or self._cancel
        ok = False
        for attempt in range(2):
            if cancel.is_set() or port != self.port:
                return
            try:
                reply = _local(port, "/api/chat", {
                    "model": MODEL, "messages": [{"role": "user", "content": "请只回复可用"}],
                    "think": False, "stream": False, "options": {"num_predict": 8, "temperature": 0}})
                value = reply["message"]["content"]
                ok = isinstance(value, str) and bool(value.strip())
                break
            except (ConnectionError, http.client.IncompleteRead):
                if not attempt:
                    cancel.wait(.25)
            except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
                break
        if port == self.port and cancel is self._cancel and not cancel.is_set():
            self.elapsed = time.monotonic() - self.started
            if not ok:
                self.reason = "模型加载失败，请关闭占用内存的程序后重试。"
            self.phase = "ready" if ok else "failed"
