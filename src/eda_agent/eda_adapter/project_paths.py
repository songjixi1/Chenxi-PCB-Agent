"""半离线工程列表只追加独立目录，既有工程、其他设置和原路径保持不变。"""

from __future__ import annotations

import json
import os
import re
import stat
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from typing import Any

from . import capture
from .client import _blank_session, _scratch
from .offline import _unique
from .online_project import ids, local_client
from .write_permit import require_write

OP = "register_project_root"


def observe(root: Path, index: Path) -> dict[str, Any]:
    client = local_client()
    with TemporaryDirectory(dir=_scratch(root)) as tmp, _blank_session(client) as session:
        result = capture._read(
            client,
            session,
            Path(tmp) / "roots.js",
            """
const fs=eda.sys_FileSystem, env=eda.sys_Environment, P=eda.dmt_Project;
const account=(await env.getUserInfo())?.uuid;
if (!account || !await env.isHalfOfflineMode() || await P.getCurrentProjectInfo()!=null)
    return {ok:false,stage:"无独立半离线会话"};
const roots=await fs.getProjectsPaths(), entries=[];
for (const folder of roots) {
    const ids=await P.getAllProjectsUuid(folder);
    if(!Array.isArray(ids) || new Set(ids).size!==ids.length) return {ok:false,stage:"工程目录重复"};
    for (const id of ids) {
        const info=await P.getProjectInfo(id);
        if (info?.friendlyName===args.name || args.ids.includes(id)) {
            entries.push({root:folder,id,name:info?.friendlyName,
                valid:info?.itemType==="Project" && info.uuid===id &&
                    (info.teamUuid===account || info.teamUuid===folder)});
        }
    }
}
return {ok:account===(await env.getUserInfo())?.uuid, account, roots, entries,
        eda:await fs.getEdaPath(), docs:await fs.getDocumentsPath()};
""",
            {"name": index.stem, "ids": ids(index)},
        )
    return dict(result, version=client.version)


def append_root(raw: bytes, folder: Path) -> tuple[list[str], bytes]:
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    roots = data["APP_PROJECT_DIR"]
    if (
        not isinstance(roots, list)
        or not roots
        or not folder.is_absolute()
        or not all(isinstance(s, str) and Path(s).is_absolute() for s in roots)
    ):
        raise ValueError("客户端工程目录格式异常")
    paths = [Path(s).resolve() for s in roots]
    if len(set(paths)) != len(paths):
        raise ValueError("已有重复扫描目录，请先核实")
    if folder in paths:
        return roots, raw
    if any(folder.is_relative_to(p) or p.is_relative_to(folder) for p in paths):
        raise ValueError("目录嵌套，避免重复扫描")
    (match,) = re.finditer(rb'"APP_PROJECT_DIR"\s*:\s*(?=\[)', raw)
    tail = raw[match.end() :].decode("utf-8")
    values, end = json.JSONDecoder().raw_decode(tail)
    if values != roots:
        raise ValueError("工程目录属性不唯一")
    offset = match.end() + len(tail[: end - 1].encode())
    result = (
        raw[:offset] + b"," + json.dumps(str(folder), ensure_ascii=False).encode() + raw[offset:]
    )
    expected = dict(data, APP_PROJECT_DIR=[*roots, str(folder)])
    if json.loads(result.decode("utf-8-sig"), object_pairs_hook=_unique) != expected:
        raise ValueError("目录追加引起额外配置变化")
    return roots, result


def configuration(env: dict[str, Any], folder: Path) -> dict[str, Any]:
    parent = Path(env["eda"])
    path = parent / "config.json"
    info = path.lstat()
    if (
        not parent.is_absolute()
        or parent.parent != Path(env["docs"])
        or parent.name.lower() not in {"lceda-pro", "easyeda-pro"}
        or path.resolve(strict=True) != path
        or info.st_nlink != 1
        or not stat.S_ISREG(info.st_mode)
        or info.st_size > 1 << 20
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("客户端本机配置位置无法核实")
    raw = path.read_bytes()
    roots, after = append_root(raw, folder)
    return dict(
        config=str(path),
        identity=[info.st_dev, info.st_ino],
        roots=roots,
        before_sha256=sha256(raw).hexdigest(),
        after_sha256=sha256(after).hexdigest(),
    )


def _publish(
    path: Path, identity: list[int], before: str, after: str, folder: Path, expiry: int
) -> None:
    """在本机 NTFS 上事务提交现有配置，不创建旁路工程，不直接截断原文件。"""
    import ctypes as ct
    import msvcrt
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID

    kernel = ct.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)
    ktm = ct.WinDLL("ktmw32.dll", use_last_error=True, winmode=0x800)
    ktm.CreateTransaction.argtypes = [LPVOID, LPVOID, DWORD, DWORD, DWORD, DWORD, LPCWSTR]
    ktm.CreateTransaction.restype = HANDLE
    ktm.CommitTransaction.argtypes = [HANDLE]
    ktm.CommitTransaction.restype = BOOL
    kernel.CloseHandle.argtypes = [HANDLE]
    kernel.CreateFileTransactedW.argtypes = [
        LPCWSTR,
        DWORD,
        DWORD,
        LPVOID,
        DWORD,
        DWORD,
        HANDLE,
        HANDLE,
        LPVOID,
        LPVOID,
    ]
    kernel.CreateFileTransactedW.restype = HANDLE
    tx = ktm.CreateTransaction(None, None, 0, 0, 0, 10000, None)
    if tx in (None, HANDLE(-1).value):
        raise ct.WinError(ct.get_last_error())
    try:
        # 只打开已存在的普通文件，独占写入并拒绝末端重解析。
        handle = kernel.CreateFileTransactedW(
            str(path), 0xC0000000, 0, None, 3, 0x00200080, None, tx, None, None
        )
        if handle in (None, HANDLE(-1).value):
            raise ct.WinError(ct.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except BaseException:
            kernel.CloseHandle(handle)
            raise
        with os.fdopen(fd, "r+b") as stream:
            info = os.fstat(fd)
            raw = stream.read((1 << 20) + 1)
            if (
                [info.st_dev, info.st_ino] != identity
                or info.st_nlink != 1
                or sha256(raw).hexdigest() != before
            ):
                raise ValueError("客户端配置已发生变化")
            _, proposed = append_root(raw, folder)
            if sha256(proposed).hexdigest() != after or proposed == raw:
                raise ValueError("待提交工程目录与批准内容不符")
            stream.seek(0)
            stream.write(proposed)
            stream.flush()
            stream.seek(0)
            if stream.read() != proposed:
                raise ValueError("目录提交前核验失败")
        if time() * 1000 >= expiry:
            raise ValueError("登记许可已过期")
        if not ktm.CommitTransaction(tx):
            raise ct.WinError(ct.get_last_error())
    finally:
        kernel.CloseHandle(tx)


def register(backend: object) -> None:
    permit = require_write(backend, OP)
    data = permit.baseline
    cfg = data["configuration"]
    index = Path(data["local_project_path"])
    if str(index.parent.parent) != data["add_root"]:
        raise ValueError("仅允许登记该工程专属目录")
    path = Path(cfg["config"])
    _publish(
        path,
        cfg["identity"],
        cfg["before_sha256"],
        cfg["after_sha256"],
        index.parent.parent,
        permit.expires_ms,
    )
    if sha256(path.read_bytes()).hexdigest() != cfg["after_sha256"]:
        raise ValueError("登记结果未知，须重新核对设置")
