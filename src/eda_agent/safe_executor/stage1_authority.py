"""复用二阶段独立账户与固定证书验签，隔离用途，执行端不含签发能力。执行机只信任独立管理员固定的工程师 SID 和证书。"""

import base64
import hashlib
import json
import os
import re
import subprocess
from datetime import UTC, datetime
from typing import Any

from .approval import Decision, _checked, _utc_now

DOMAIN = "eda-agent/execution-approval/v1"
TTL = 15 * 60
_MAX_SIZE = 65536
_SHA = re.compile("[0-9a-f]{64}")
_SID = re.compile(r"S-1-5-21-(?:[0-9]{1,10}-){3}[0-9]{1,10}")
_FIELDS = {
    "executor",
    "machine_sha256",
    "domain",
    "approval_id",
    "approver",
    "certificate_sha256",
    "plan_id",
    "approved_digest",
    "approved_at",
    "expires_at",
    "nonce",
}

# 仅调用系统自带的 .NET 库。命令为固定文本，所有外部数据都经标准输入传递。
_WINDOWS = r"""
$ErrorActionPreference = 'Stop'
$parts = [Console]::In.ReadToEnd().Split('|')
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$sid = $user.User.Value
function Get-ExecutionComputer {
    if (!$user.Name.StartsWith(([Environment]::MachineName + '\'),
        [StringComparison]::OrdinalIgnoreCase)) { throw 'IDENTITY' }
    $principal = [Security.Principal.WindowsPrincipal]::new($user)
    if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -or
        ($sid -match '-500$') -or ($user.Groups.Value -contains 'S-1-5-32-544')) {
        throw 'WRITABLE'
    }
    $machine = [Environment]::MachineName.ToUpperInvariant() + '|' + $user.User.AccountDomainSid.Value
    $sha = [Security.Cryptography.SHA256]::Create()
    $data = [Text.Encoding]::UTF8.GetBytes($machine)
    return [BitConverter]::ToString($sha.ComputeHash($data)).Replace('-','').ToLowerInvariant()
}
function Read-ExecutionPolicy {
    $base = [Microsoft.Win32.RegistryKey]::OpenBaseKey(
        [Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryView]::Registry64)
    $path = 'SOFTWARE\EDAAgent\ExecutionApproval'
    $key = $base.OpenSubKey($path)
    if (!$key) { throw 'NO_POLICY' }
    $machine = Get-ExecutionComputer
    foreach ($p in @('SOFTWARE','SOFTWARE\EDAAgent',$path)) {
        foreach ($flag in @('SetValue','CreateSubKey','Delete','ChangePermissions','TakeOwnership')) {
            try {
                $write = $base.OpenSubKey($p,
                    [Microsoft.Win32.RegistryKeyPermissionCheck]::Default,
                    [Security.AccessControl.RegistryRights]$flag)
            } catch [UnauthorizedAccessException] { continue }
              catch [Security.SecurityException] { continue }
            if ($write) { $write.Dispose(); throw 'WRITABLE' }
            throw 'NO_POLICY'
        }
    }
    foreach ($name in @('EngineerSid', 'CertificateSha256', 'ExecutorSid', 'MachineSha256')) {
        if ($key.GetValueKind($name) -ne [Microsoft.Win32.RegistryValueKind]::String) {
            throw 'NO_POLICY'
        }
    }
    $engineer = $key.GetValue('EngineerSid')
    $pin = $key.GetValue('CertificateSha256')
    if (($engineer -cnotmatch '^S-1-5-21-(?:[0-9]{1,10}-){3}[0-9]{1,10}$') -or
        ($pin -cnotmatch '^[0-9a-f]{64}$')) { throw 'NO_POLICY' }
    $executor = $key.GetValue('ExecutorSid')
    if (($machine -cne $key.GetValue('MachineSha256')) -or ($engineer -ceq $executor) -or
        ($executor -cnotmatch '^S-1-5-21-(?:[0-9]{1,10}-){3}[0-9]{1,10}$') -or
        ($executor.Substring(0, $executor.LastIndexOf('-')) -cne $user.User.AccountDomainSid.Value) -or
        ($engineer.Substring(0, $engineer.LastIndexOf('-')) -cne $user.User.AccountDomainSid.Value) -or
        ($sid -cne $executor)) {
        throw 'IDENTITY'
    }
    return @($engineer, $pin, $executor, $machine)
}
function Test-ExecutionUsage($cert, [string]$owner) {
    $name = $cert.GetNameInfo('SimpleName', $false)
    $dns = $cert.GetNameInfo('DnsName', $false)
    if ([string]::IsNullOrWhiteSpace($name) -or ($name -match '(^|\.)localhost\.?$') -or
        ($dns -match '(^|\.)localhost\.?$') -or (($cert.Subject -eq $cert.Issuer) -and
            ($cert.Subject -cne ('CN=EDA-Execution-Engineer-' + $owner))) -or
        $cert.Extensions['2.5.29.19'].CertificateAuthority) { throw 'CERTIFICATE' }
    $eku = $cert.Extensions['2.5.29.37']
    $documentSigning = $false
    foreach ($oid in $eku.EnhancedKeyUsages) {
        if ($oid.Value -in @('1.3.6.1.4.1.311.10.3.12','1.3.6.1.5.5.7.3.36')) {
            $documentSigning = $true
        }
    }
    if (!$documentSigning) { throw 'CERTIFICATE' }
    $usage = $cert.Extensions['2.5.29.15']
    if (!$usage -or !($usage.KeyUsages -band
        [Security.Cryptography.X509Certificates.X509KeyUsageFlags]::DigitalSignature)) {
        throw 'CERTIFICATE'
    }
    if (($cert.NotBefore -gt [datetime]::Now) -or ($cert.NotAfter -le [datetime]::Now)) {
        throw 'CERTIFICATE'
    }
}
function Test-ExecutionCertificate($cert, [string]$owner = $sid) {
    Test-ExecutionUsage $cert $owner
    $rsa = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPublicKey($cert)
    if (!$rsa -or ($rsa.KeySize -lt 2048)) { throw 'CERTIFICATE' }
    $sha = [Security.Cryptography.SHA256]::Create()
    return [BitConverter]::ToString($sha.ComputeHash($cert.RawData)).Replace('-','').ToLowerInvariant()
}
$sha256 = [Security.Cryptography.HashAlgorithmName]::SHA256
$padding = [Security.Cryptography.RSASignaturePadding]::Pkcs1
"""
_ACTIONS = {
    "verify": r"""
        $trust = Read-ExecutionPolicy
        if (($trust[0] -cne $parts[0]) -or ($trust[1] -cne $parts[1]) -or
            ($trust[2] -cne $parts[5]) -or ($trust[3] -cne $parts[6])) { throw 'IDENTITY' }
        $der = [Convert]::FromBase64String($parts[2])
        $sha = [Security.Cryptography.SHA256]::Create()
        if ([BitConverter]::ToString($sha.ComputeHash($der)).Replace('-','').ToLowerInvariant() -cne
            $trust[1]) { throw 'CERTIFICATE' }
        if ([Security.Cryptography.X509Certificates.X509Certificate2]::GetCertContentType($der) -ne
            [Security.Cryptography.X509Certificates.X509ContentType]::Cert) { throw 'CERTIFICATE' }
        $cert = [Security.Cryptography.X509Certificates.X509Certificate2]::new($der)
        if ((Test-ExecutionCertificate $cert $trust[0]) -cne $trust[1]) { throw 'CERTIFICATE' }
        $rsa = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPublicKey($cert)
        $store = [Security.Cryptography.X509Certificates.X509Store]::new('My', 'CurrentUser')
        $store.Open([Security.Cryptography.X509Certificates.OpenFlags]::ReadOnly)
        foreach ($copy in $store.Certificates.Find('FindByThumbprint', $cert.Thumbprint, $false)) {
            if ($copy.HasPrivateKey) { throw 'IDENTITY' }
        }
        if (!$rsa.VerifyData([Convert]::FromBase64String($parts[3]),
            [Convert]::FromBase64String($parts[4]), $sha256, $padding)) { throw 'SIGNATURE' }
        [Console]::Write('OK|verified')
    """,
}
_ERRORS = {
    "NO_POLICY": "缺少有效的公共执行只读信任策略",
    "WRITABLE": "当前账户可改信任策略或已提升权限",
    "IDENTITY": "签发账户、执行账户或证书指纹与独立信任策略不符",
    "CERTIFICATE": "要求个人文档签名证书。拒绝 localhost、非专用自签名、仅 TLS、无效、过期或与策略不符的证书",
    "SIGNATURE": "人工审批签名无效",
}


def _windows(action: str, *parts: str) -> list[str]:
    if os.name != "nt":
        raise ValueError("需要 Windows 独立签发与验签环境")
    script = (
        _WINDOWS
        + "\ntry {\n"
        + _ACTIONS[action]
        + "\n} catch { [Console]::Write('ERR|' + $_.Exception.Message); exit 1 }"
    )
    try:
        result = subprocess.run(
            [
                r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
                "-NoProfile",
                "-NoLogo",
                "-NonInteractive",
                "-Command",
                script,
            ],
            input="|".join(parts).encode("ascii"),
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Windows 身份核验或签名服务不可用") from exc
    response = result.stdout.decode("ascii", errors="replace").split("|")
    if result.returncode or response[0] != "OK":
        raise ValueError(_ERRORS.get(response[-1], "无法核实签发、信任策略或证书"))
    return response[1:]


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("utf8")


def _unique(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(fields)
    if len(fields) != len(result):
        raise ValueError("文档含重复字段")
    return result


def _parse(raw: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
    except (UnicodeError, RecursionError, ValueError) as exc:
        raise ValueError("审批或计划 JSON 非法") from exc
    if not isinstance(doc, dict):
        raise ValueError("需要 JSON 对象")
    return doc


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _decoded(value: object) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError("缺少证书或签名")
    data = base64.b64decode(value, validate=True)
    if value != _encode(data):
        raise ValueError("证书或签名编码不规范")
    return data


def _plan_fields(plan_id: str, plan_hash: str) -> None:
    if (
        not isinstance(plan_id, str)
        or not plan_id.strip()
        or len(plan_id) > 256
        or not plan_id.isprintable()
        or not isinstance(plan_hash, str)
        or not _SHA.fullmatch(plan_hash)
    ):
        raise ValueError("计划身份或摘要无效")


def verify_approval(envelope: bytes, *, plan_id: str, plan_hash: str) -> Decision:
    """在 Journal.claim 事务内调用，签名及期限核验均成功才允许占用。"""
    _plan_fields(plan_id, plan_hash)
    if not isinstance(envelope, bytes) or len(envelope) > _MAX_SIZE:
        raise ValueError("审批文件无效或超限")
    message = _parse(envelope)
    doc = message.get("record")
    if (
        set(message) != {"record", "certificate", "signature"}
        or not isinstance(doc, dict)
        or set(doc) != _FIELDS
        or any(not isinstance(doc[k], str) for k in _FIELDS - {"approved_at", "expires_at"})
    ):
        raise ValueError("审批字段不完整或超出范围")
    start, end = doc["approved_at"], doc["expires_at"]
    if (
        type(start) is not int
        or type(end) is not int
        or not 0 < start < end < 2**35
        or end - start > TTL
    ):
        raise ValueError("审批时限无效")
    if (
        doc["domain"] != DOMAIN
        or doc["plan_id"] != plan_id
        or doc["approved_digest"] != plan_hash
        or not _SID.fullmatch(doc["approver"])
        or not _SID.fullmatch(doc["executor"])
        or doc["approver"] == doc["executor"]
        or not _SHA.fullmatch(doc["machine_sha256"])
        or not _SHA.fullmatch(doc["nonce"])
        or not re.fullmatch("[0-9a-f]{32}", doc["approval_id"])
        or hashlib.sha256(_decoded(message["certificate"])).hexdigest() != doc["certificate_sha256"]
        or not _decoded(message["signature"])
    ):
        raise ValueError("审批用途、范围、身份或证书不匹配")
    response = _windows(
        "verify",
        doc["approver"],
        doc["certificate_sha256"],
        message["certificate"],
        _encode(_canonical(doc)),
        message["signature"],
        doc["executor"],
        doc["machine_sha256"],
    )
    if response != ["verified"]:
        raise ValueError("独立验签未通过")
    decision = Decision(
        approval_id=doc["approval_id"],
        purpose=DOMAIN,
        approver=doc["approver"],
        plan_id=plan_id,
        approved_digest=plan_hash,
        approved_at=datetime.fromtimestamp(start, UTC),
        expires_at=datetime.fromtimestamp(end, UTC),
        consumed=False,
        nonce=doc["nonce"],
    )
    _checked(
        decision,
        approval_id=doc["approval_id"],
        purpose=DOMAIN,
        plan_id=plan_id,
        digest=plan_hash,
        clock=_utc_now,
    )
    return decision
