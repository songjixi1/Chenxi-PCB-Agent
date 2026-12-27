"""从脱源母版组合接收工程。归档、现场和审批材料均由执行器处理。"""

from pathlib import Path
from typing import Any

from eda_agent.safe_executor.cbb_executor import apply_standalone_cbb, prepare_standalone_cbb
from eda_agent.safe_executor.cbb_scope import host_links
from eda_agent.safe_executor.human_signer import (
    init_human_signer,
    sign_manifest_dialog,
    sign_manifest_interactive,
)
from eda_agent.safe_executor.project_view import open_local_project
from eda_agent.safe_executor.standalone_instantiation import plan_standalone_instantiation

__all__ = [
    "apply_standalone_cbb",
    "init_human_signer",
    "open_local_project",
    "prepare_standalone_cbb",
    "publish_plan",
    "sign_manifest_dialog",
    "sign_manifest_interactive",
]


def publish_plan(*, output_dir: Path, **options: Any) -> dict[str, Any]:
    plan = plan_standalone_instantiation(output_dir=output_dir, **options)
    return {
        "status": "BLOCKED" if plan.reuse_review["presign"]["blockers"] else "AWAITING_APPROVAL",
        "plan_id": plan.plan_id,
        "plan_digest": plan.digest(),
        "plan_file": str(output_dir.absolute() / "cbb_instantiation_plan.json"),
        "instance_count": len(plan.instances),
        "reuse_review": plan.reuse_review,
        "protected_host_count": len(plan.preexisting_components),
        **(
            {
                "host_links": host_links(plan),
                "added_count": sum(len(i.members) for i in plan.instances),
            }
            if plan.preexisting_components
            else {}
        ),
        "board_width_mil": plan.board_width_mil,
        "board_height_mil": plan.board_height_mil,
    }
