"""复核拟裁切的资产版本。编辑草稿不能假借原归档生成未实际生效的参数。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from eda_agent.historical_assets.asset_contract import AssetContract, build_asset_contract
from eda_agent.historical_assets.library import AssetLibrary
from eda_agent.historical_assets.miner import compute_content_digest, mine_project
from eda_agent.historical_assets.models import CircuitAsset, OwnershipBinding, ProjectFormat
from eda_agent.historical_assets.project_parser import MinedProject
from eda_agent.historical_assets.storage import ensure_safe_name, library_layout


class AssetRecheck:
    """同批次每份源只重建一次。来源、归属、用户所选版本和待写出资产须一致。"""

    def __init__(
        self, project: MinedProject, root: Path | None, ownership: OwnershipBinding | None
    ) -> None:
        self.root = root
        self.ownership = ownership
        # 内存解析不带文件格式提示，补齐原扫描入口对备份归档的格式标记。
        self.source = Path(project.path).resolve()
        if self.source.suffix.lower() == ".zip":
            project = replace(project, format=ProjectFormat.EPRO2_BACKUP_ZIP)
        report = mine_project(
            project, library_root=root if ownership else None, expected_ownership=ownership
        )
        self.originals = {asset.asset_id: asset for asset in report.assets}
        if len(self.originals) != len(report.assets):
            raise ValueError("源归档重建出现重复资产身份")
        self.selected: dict[str, AssetContract] = {}

    def _current(self, original: CircuitAsset) -> CircuitAsset:
        if self.root is None:
            return original
        name = ensure_safe_name(original.asset_id)
        path = library_layout(self.root)["assets"] / f"{name}.json"
        if path.is_symlink() or path.resolve() != path or not path.is_file():
            raise ValueError("当前库缺少可校验的资产版本，请重新挖掘")
        # 仅检查当前版本；读取旧版或重建库目录不能充当执行前核验。
        return AssetLibrary(self.root).get_asset(original.asset_id)

    def _match(self, chosen: AssetContract) -> CircuitAsset:
        original = self.originals.get(chosen.asset_id)
        if original is None:
            raise ValueError("源归档中没有对应版本的资产，请重新核实成员和参数")
        current = self._current(original)
        if (
            current.asset_id != chosen.asset_id
            or current.revision != chosen.asset_revision
            or current.content_digest != chosen.asset_content_digest
            or compute_content_digest(current) != current.content_digest
            or current.provenance.ownership != self.ownership
            or Path(current.provenance.source_path).resolve() != self.source
        ):
            raise ValueError("资产版本、内容摘要或来源已变化，请重新规划")
        if original.content_digest != current.content_digest:
            raise ValueError("资产成员、参数或接口与同版源归档重建结果不符，不能裁切旧原件")
        rebuilt = build_asset_contract(current)
        if chosen != rebuilt.model_copy(update={"generated_at": chosen.generated_at}):
            raise ValueError("资产接口、审核状态或版本与重建契约不符，请重新规划")
        return current

    def check(
        self,
        asset: CircuitAsset | None,
        contract: AssetContract | None,
        members: dict[str, str],
        anchor: str | None,
    ) -> AssetContract:
        if asset is not None:
            if contract is not None or compute_content_digest(asset) != asset.content_digest:
                raise ValueError("所选资产内容摘要已失效，请重新验证")
            contract = build_asset_contract(asset)
        if contract is None:
            raise ValueError("未提供资产或计划契约")
        current = self._match(contract)
        uid = current.pcb_reference.anchor_uid
        if (
            {c.designator: c.unique_id for c in current.components} != members
            or len(current.components) != len(members)
            or (uid is not None and (anchor is None or members.get(anchor) != uid))
        ):
            raise ValueError("选定资产的成员或锚点 UID 与提取范围不一致")
        if (
            contract.asset_id in self.selected
            and self.selected[contract.asset_id].contract_digest != contract.contract_digest
        ):
            raise ValueError("一个批次不可混用同一资产的不同版本")
        self.selected[contract.asset_id] = contract.model_copy(deep=True)
        return contract

    def recheck(self) -> None:
        for contract in self.selected.values():
            self._match(contract)
