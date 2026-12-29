"""按显式指派和归档实网核对低侧差分采样。无编辑器会话、无器件库查询。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
from pydantic import ValidationError

from eda_agent.safe_executor.historical_source import BoardRead

from .circuit import Circuit
from .model import Channel, Request, Review, Row, calculate


def _validation(exc: ValidationError) -> list[Row]:
    return [
        dict(
            issue="MISSING_INPUT" if err["type"] == "missing" else "INVALID_INPUT",
            field=".".join(map(str, err["loc"])),
            reason=err["type"],
        )
        for err in exc.errors(include_input=False, include_url=False)
    ]


def audit_parameters(archive: Path, config: Row) -> Row:
    """每条通道独立输出端点、取值、假设和静态读数，不推断可用工作电流。"""
    return _audit_parameters(BoardRead(archive), config)


def _audit_parameters(archive: BoardRead, config: Row) -> Row:
    issues: list[Row] = []
    details: list[Row] = []
    report: Row = dict(
        schema="xingluoyin.drive-parameters/1",
        issues=issues,
        details=details,
        scope="只核对所指单元符号、PCB 逻辑端点和给定假设下的静态直流模型。分流低端按模拟地等电位，忽略负载、寄生及饱和。未验实铜、ADC 功能、动态、温漂、盲区或保护安全。",
    )
    try:
        req = Request.model_validate(config)
        if archive.path.suffix.lower() != ".epro2":
            raise Review("INVALID_INPUT", "需要单一宿主 .epro2")
        circuit = Circuit(archive)
        report["identity"] = circuit.identity
        report["assumptions"] = req.model_dump(exclude={"channels"})
        report["unverified"] = [
            name
            for wanted, name in (
                (req.corners, "未指定偏差角点，仅算标称"),
                (req.peak_a, "未指定正负电流探点"),
                (req.limits, "未指定判定上下界，不作达标结论"),
            )
            if not wanted
        ]
        digest = circuit.identity["archive_sha256"]
        if req.archive_sha256 and req.archive_sha256.lower() != digest:
            raise Review("BASELINE_CHANGED", "配置绑定的归档已变化")
        for i, raw in enumerate(req.channels):
            detail: Row = dict(index=i, devices={}, endpoints={}, resistors={})
            details.append(detail)
            try:
                channel = Channel.model_validate(raw)
                detail["channel"] = channel.model_dump(exclude_none=True)
                circuit.trace(channel, detail)
                with np.errstate(over="raise", divide="raise", invalid="raise"):
                    errors = calculate(req, detail)
            except ValidationError as exc:
                errors = _validation(exc)
            except Review as err:
                errors = [err.issue]
            except (OverflowError, FloatingPointError):
                errors = [dict(issue="INVALID_RANGE", detail="数值超出计算范围")]
            detail["status"] = "REVIEW" if errors else "CHECKED"
            issues.extend(dict(error, index=i) for error in errors)
        with archive.path.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                raise Review("BASELINE_CHANGED", "核查期间归档变化")
    except ValidationError as exc:
        issues.extend(_validation(exc))
    except Review as err:
        issues.append(err.issue)
    report.update(ok=not issues, status="REVIEW" if issues else "CHECKED")
    return report
