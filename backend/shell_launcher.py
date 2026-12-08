"""Trusted launcher: drop privileges, apply limits and deny network syscalls."""
from __future__ import annotations
import ctypes, errno, os, platform, resource, sys

class SockFilter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte), ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint32)]

class SockFprog(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("filter", ctypes.POINTER(SockFilter))]

def _deny_network_and_privilege_syscalls() -> None:
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        blocked = [41,42,43,44,45,46,47,48,49,50,51,52,53,54,55,288,425,426,427,101,155,165,166,272,308,298,321,250,310,311,304,175,176,246,169,323,112,109,62,200,234,424]
    elif machine in {"aarch64", "arm64"}:
        blocked = [198,203,202,206,207,211,212,210,200,201,204,205,199,208,209,242,425,426,427,117,41,40,39,97,268,241,280,219,270,271,265,105,106,104,142,282,157,154,129,130,131,424]
    else:
        raise RuntimeError("Embedded shell is supported only on Linux x86_64 and aarch64.")
    instructions = [SockFilter(0x20, 0, 0, 0)]
    deny = 0x00050000 | errno.EPERM
    for number in blocked:
        instructions.extend((SockFilter(0x15, 0, 1, number), SockFilter(0x06, 0, 0, deny)))
    instructions.append(SockFilter(0x06, 0, 0, 0x7FFF0000))
    filters = (SockFilter * len(instructions))(*instructions)
    program = SockFprog(len(instructions), filters)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.restype = ctypes.c_int
    if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE: hide this job from sibling jobs
        raise OSError(ctypes.get_errno(), "PR_SET_DUMPABLE failed")
    if libc.prctl(38, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS failed")
    if libc.prctl(22, 2, ctypes.byref(program), 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Could not install shell seccomp filter")

def main() -> None:
    if len(sys.argv) != 7:
        raise SystemExit("Invalid launcher arguments.")
    language, uid_text, gid_text, timeout_text, code, python_exe = sys.argv[1:]
    uid, gid, timeout = int(uid_text), int(gid_text), int(timeout_text)
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
    elif os.geteuid() != uid or os.getegid() != gid:
        raise SystemExit("Shell runner identity does not match the configured unprivileged user.")
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (timeout, timeout + 1))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1_048_576, 1_048_576))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    resource.setrlimit(resource.RLIMIT_NPROC, (16, 16))
    resource.setrlimit(resource.RLIMIT_STACK, (8 * 1024 * 1024, 8 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
    _deny_network_and_privilege_syscalls()
    if language == "bash":
        os.execve("/bin/bash", ["/bin/bash", "--noprofile", "--norc", "-c", code], dict(os.environ))
    if language == "python":
        os.execve(python_exe, [python_exe, "-I", "-S", "-c", code], dict(os.environ))
    raise SystemExit("Unsupported language.")

if __name__ == "__main__":
    main()
