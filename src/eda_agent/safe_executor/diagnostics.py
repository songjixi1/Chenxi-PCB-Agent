"""安全执行器的只读诊断入口，不接受用户命令、工程路径或脚本。"""

from pathlib import Path

from eda_agent.eda_adapter.client import (
    Environment,
    Validation,
    detect,
    probe_environment,
    validate_records,
)

_ROOT = Path(__file__).resolve().parents[3]


def inspect_client() -> Environment:
    return probe_environment(detect(), _ROOT)


def check_format(payload: bytes) -> Validation:
    evidence = validate_records(detect(), _ROOT, payload)
    if evidence.errors:
        raise ValueError("工程记录未通过原生格式校验", evidence)
    return evidence
