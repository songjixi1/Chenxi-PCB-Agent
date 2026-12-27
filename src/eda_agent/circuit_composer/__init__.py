"""跨工程电路组合的离线 CBB 提取与待审批 SafeExecutor 执行计划准备。"""

from .composer import (
    CompositionExtractionResult,
    prepare_cbb_execution_plan,
    verify_extracted_composition,
)
from .evidence import (
    build_approval_request,
    build_phase3_evidence,
    components_from_reopened_archive,
    receiver_ref_from_receipt,
    render_phase3_evidence_markdown,
    write_approval_request,
    write_phase3_evidence,
)

__all__ = [
    "CompositionExtractionResult",
    "build_approval_request",
    "build_phase3_evidence",
    "components_from_reopened_archive",
    "prepare_cbb_execution_plan",
    "receiver_ref_from_receipt",
    "render_phase3_evidence_markdown",
    "verify_extracted_composition",
    "write_approval_request",
    "write_phase3_evidence",
]
