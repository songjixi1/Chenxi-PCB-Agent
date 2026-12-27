"""可信人工审批签发辅助（P0-1：强绑定规范哈希与有效期，严禁 AI / 外部 Agent 代批）。"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from contracts import (
    ApprovalPurpose,
    ApprovalRecord,
    CompensationPlan,
    ExecutionPlan,
    PersonalLibAuth,
    PreflightReport,
    canonical_digest,
)

FORBIDDEN_AI_APPROVER_PREFIXES: tuple[str, ...] = (
    "ai-",
    "ai_",
    "agent-",
    "agent_",
    "llm-",
    "bot-",
    "auto-",
    "codex",
    "antigravity",
    "gemini",
    "gpt",
)


def _validate_human_approver(approver: str) -> str:
    cleaned = approver.strip()
    if not cleaned:
        raise ValueError("人工审批人标识不得为空")
    lower = cleaned.lower()
    if any(lower.startswith(prefix) for prefix in FORBIDDEN_AI_APPROVER_PREFIXES):
        raise ValueError(f"安全红线阻断：严禁 AI 或外部 Agent ({cleaned}) 代替人工审批")
    return cleaned


def issue_human_approval(
    *,
    plan: ExecutionPlan | CompensationPlan,
    approver: str,
    purpose: ApprovalPurpose,
    source_project_uuid: str,
    target_scope: dict[str, Any],
    preflight: PreflightReport | None = None,
    ttl_minutes: int = 15,
    partition_digest: str | None = None,
    port_confirmations_digest: str | None = None,
    personal_lib_authorization: PersonalLibAuth | None = None,
    now: datetime | None = None,
) -> ApprovalRecord:
    """在人工显式确认后签发限时一次性 ApprovalRecord（强绑定重算规范哈希）。"""
    human = _validate_human_approver(approver)
    if ttl_minutes <= 0 or ttl_minutes > 120:
        raise ValueError("审批有效期 ttl_minutes 必须在 1～120 分钟之间")

    recomputed = canonical_digest(plan)
    if preflight is not None:
        if not preflight.passed:
            raise ValueError("只读预检未通过，禁止签发人工审批记录")
        if preflight.recomputed_plan_hash != recomputed:
            raise ValueError("计划内容在预检后已发生变化，请重新执行只读预检")

    plan_id = plan.compensation_plan_id if isinstance(plan, CompensationPlan) else plan.plan_id
    ts = now or datetime.now(UTC)
    nonce = secrets.token_hex(16)
    return ApprovalRecord(
        approval_id=f"appr-{plan_id}-{nonce[:8]}",
        purpose=purpose,
        plan_id=plan_id,
        plan_hash=recomputed,
        source_project_uuid=source_project_uuid,
        target_scope=dict(target_scope),
        partition_digest=partition_digest,
        port_confirmations_digest=port_confirmations_digest,
        personal_lib_authorization=personal_lib_authorization,
        approver=human,
        approved_at=ts,
        expires_at=ts + timedelta(minutes=ttl_minutes),
        one_time_nonce=nonce,
        consumed=False,
    )
