"""仅供真人签发端使用。Windows CNG 私钥以当前用户独占的二进制文件保存。"""

from __future__ import annotations

import ctypes as c
import os
import secrets
import struct
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from io import FileIO
from pathlib import Path

if os.name == "nt":
    import msvcrt

# BCRYPT_RSAPRIVATE_BLOB 的固定头、指数、模数和两个素数。
_HEADER = struct.pack("<4s5I", b"RSA2", 3072, 3, 384, 192, 192) + b"\x01\x00\x01"
_SIZE = len(_HEADER) + 384 + 192 * 2
_SPKI = bytes.fromhex("308201a2300d06092a864886f70d01010105000382018f003082018a0282018100")


class _Attributes(c.Structure):
    _fields_ = [("size", c.c_ulong), ("descriptor", c.c_void_p), ("inherit", c.c_int)]


def _private_file(path: Path, *, create: bool) -> FileIO:
    """从创建时即禁止继承权限。写前、读前均以同一个独占句柄核验所有者和访问表。"""
    kernel = c.WinDLL("kernel32.dll", winmode=0x800, use_last_error=True)
    api = c.WinDLL("advapi32.dll", winmode=0x800, use_last_error=True)
    with ExitStack() as stack:
        # 当前有效令牌（-6），TokenUser 的首字段指向 SID。
        user, size = c.create_string_buffer(128), c.c_ulong()
        sid = c.c_wchar_p()
        if not api.GetTokenInformation(c.c_void_p(-6), 1, user, len(user), c.byref(size)) or not (
            api.ConvertSidToStringSidW(c.c_void_p.from_buffer(user), c.byref(sid))
        ):
            raise ValueError("无法核实当前签发账户")
        stack.callback(kernel.LocalFree, sid)
        expected = f"O:{sid.value}D:P(A;;FA;;;{sid.value})"
        descriptor = c.c_void_p()
        if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            expected, 1, c.byref(descriptor), None
        ):
            raise ValueError("无法构建私钥独占权限")
        stack.callback(kernel.LocalFree, descriptor)
        canonical = c.c_wchar_p()
        if not api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 5, c.byref(canonical), None
        ):
            raise ValueError("无法规范化私钥独占权限")
        stack.callback(kernel.LocalFree, canonical)
        attrs = _Attributes(c.sizeof(_Attributes), descriptor, False)
        kernel.CreateFileW.restype = c.c_void_p
        # GENERIC_WRITE | READ_CONTROL / GENERIC_READ，CREATE_NEW / OPEN_EXISTING。
        handle = kernel.CreateFileW(
            str(path),
            0x40020000 if create else 0x80000000,
            0,
            c.byref(attrs) if create else None,
            1 if create else 3,
            0x00200000,
            None,  # FILE_FLAG_OPEN_REPARSE_POINT，拒绝跟随文件链接。
        )
        if handle == c.c_void_p(-1).value:
            raise c.WinError(c.get_last_error())
        try:
            actual, text = c.c_void_p(), c.c_wchar_p()
            # SE_FILE_OBJECT，OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION。
            if api.GetSecurityInfo(
                c.c_void_p(handle), 1, 5, None, None, None, None, c.byref(actual)
            ):
                raise ValueError("无法读取私钥访问权限")
            stack.callback(kernel.LocalFree, actual)
            if not api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                actual, 1, 5, c.byref(text), None
            ):
                raise ValueError("无法核验私钥访问权限")
            stack.callback(kernel.LocalFree, text)
            if text.value != canonical.value:
                raise ValueError("私钥必须由当前签发账户独占")
            fd = msvcrt.open_osfhandle(
                handle, os.O_BINARY | (os.O_WRONLY if create else os.O_RDONLY)
            )
        except BaseException:
            kernel.CloseHandle(c.c_void_p(handle))
            raise
        return FileIO(fd, "wb" if create else "rb")


@contextmanager
def _rsa() -> Iterator[tuple[c.WinDLL, c.c_void_p, c.c_void_p, c.Array[c.c_char]]]:
    if os.name != "nt":
        raise ValueError("真人签发需要 Windows CNG")
    algorithm, key = c.c_void_p(), c.c_void_p()
    raw = c.create_string_buffer(_SIZE)
    try:
        cng = c.WinDLL("bcrypt.dll", winmode=0x800)
        if cng.BCryptOpenAlgorithmProvider(c.byref(algorithm), "RSA", None, 0):
            raise ValueError("系统 RSA 服务不可用")
        try:
            yield cng, algorithm, key, raw
        finally:
            if key.value:
                cng.BCryptDestroyKey(key)
            cng.BCryptCloseAlgorithmProvider(algorithm, 0)
    except FileExistsError:
        raise
    except (OSError, AttributeError, c.ArgumentError) as exc:
        raise ValueError("私钥文件或 Windows 签发服务不可用") from exc
    finally:
        c.memset(raw, 0, len(raw))


def generate_key(path: Path) -> bytes:
    """新建私钥，返回对应的 SPKI 公钥。"""
    with _rsa() as (cng, algorithm, key, raw):
        size = c.c_ulong()
        if (
            cng.BCryptGenerateKeyPair(algorithm, c.byref(key), 3072, 0)
            or cng.BCryptFinalizeKeyPair(key, 0)
            or cng.BCryptExportKey(key, None, "RSAPRIVATEBLOB", raw, len(raw), c.byref(size), 0)
            or size.value != _SIZE
            or c.string_at(raw, len(_HEADER)) != _HEADER
        ):
            raise ValueError("生成或导出 RSA 私钥失败")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(secrets.token_hex(16) + ".tmp")
        output = _private_file(temp, create=True)
        try:
            with output:
                if output.write(raw) != _SIZE:
                    raise ValueError("私钥写入不完整")
                os.fsync(output.fileno())
            temp.rename(path)  # Windows 同目录原子发布，目标已存在时拒绝覆盖。
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        modulus = c.string_at(c.byref(raw, len(_HEADER)), 384)
        return _SPKI + modulus + bytes.fromhex("0203010001")


def sign_payload(path: Path, payload: bytes) -> bytes:
    """对已由真人确认的内容做 RSA-3072 PKCS#1 v1.5 SHA-256 签名。"""
    with _rsa() as (cng, algorithm, key, raw):
        with _private_file(path, create=False) as source:
            if (
                os.fstat(source.fileno()).st_nlink != 1
                or source.readinto(raw) != _SIZE
                or source.read(1)
                or c.string_at(raw, len(_HEADER)) != _HEADER
            ):
                raise ValueError("私钥存在硬链接或格式错误")
        if cng.BCryptImportKeyPair(
            algorithm, None, "RSAPRIVATEBLOB", c.byref(key), raw, len(raw), 0
        ):
            raise ValueError("无法载入真人签发私钥")
        digest, padding = sha256(payload).digest(), c.c_wchar_p("SHA256")
        signature, size = c.create_string_buffer(384), c.c_ulong()
        # BCRYPT_PAD_PKCS1 = 2。
        if cng.BCryptSignHash(
            key, c.byref(padding), digest, len(digest), signature, len(signature), c.byref(size), 2
        ) or size.value != len(signature):
            raise ValueError("真人签名失败")
        return signature.raw
