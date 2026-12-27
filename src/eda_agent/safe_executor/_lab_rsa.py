"""共用 Windows CNG 验签原语。调用方分别固定方案审查和实验写入的信任根。"""

import ctypes
import os
import struct
from hashlib import sha256


def public_blob(der: bytes, pin: str) -> bytes:
    # 仅解析该固定 SPKI 模板。指数为 65537，模数 384 字节，大端。
    header = bytes.fromhex("308201a2300d06092a864886f70d01010105000382018f003082018a0282018100")
    if (
        sha256(der).hexdigest() != pin
        or len(der) != 422
        or not der.startswith(header)
        or der[-5:] != bytes.fromhex("0203010001")
        or der[33] < 128
    ):
        raise ValueError("实验公钥与本轮固定指纹或格式不符")
    # BCRYPT_RSAPUBLIC_BLOB，只有指数和模数，禁止导入私钥。
    return struct.pack("<4s5I", b"RSA1", 3072, 3, 384, 0, 0) + der[-3:] + der[33:-5]


def verify_signature(blob: bytes, payload: bytes, signature: bytes) -> None:
    if os.name != "nt" or len(signature) != 384:
        raise ValueError("实验验签环境或签名长度无效")
    digest = sha256(payload).digest()
    algorithm, key = ctypes.c_void_p(), ctypes.c_void_p()
    # BCRYPT_PKCS1_PADDING_INFO 只有一个宽字符串指针字段。
    padding = ctypes.c_wchar_p("SHA256")
    try:
        cng = ctypes.WinDLL("bcrypt.dll", winmode=0x800)  # 只从系统目录载入。
        if cng.BCryptOpenAlgorithmProvider(ctypes.byref(algorithm), "RSA", None, 0):
            raise ValueError("系统 RSA 服务不可用")
        try:
            if cng.BCryptImportKeyPair(
                algorithm, None, "RSAPUBLICBLOB", ctypes.byref(key), blob, len(blob), 0
            ):
                raise ValueError("无法载入实验公钥")
            try:
                # BCRYPT_PAD_PKCS1 = 2。只接受系统验签返回的 STATUS_SUCCESS。
                if cng.BCryptVerifySignature(
                    key, ctypes.byref(padding), digest, len(digest), signature, len(signature), 2
                ):
                    raise ValueError("总控实验签名无效")
            finally:
                cng.BCryptDestroyKey(key)
        finally:
            cng.BCryptCloseAlgorithmProvider(algorithm, 0)
    except (OSError, AttributeError, ctypes.ArgumentError) as exc:
        raise ValueError("无法核实实验签名") from exc
