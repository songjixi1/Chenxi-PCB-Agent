"""案例 B 的内存派生与原生格式校验。此步骤不创建 CBB 库资产。"""

from collections.abc import Mapping
from dataclasses import dataclass

from eda_agent.eda_adapter.client import Validation
from eda_agent.eda_adapter.extract import DerivedRecords, Selection, derive_records
from eda_agent.eda_adapter.pin_geometry import GeometryReadback

from .diagnostics import check_format


@dataclass(frozen=True, slots=True)
class ValidatedExtraction:
    records: DerivedRecords
    validation: Validation


def check_extraction(
    payload: bytes,
    *,
    max_bytes: int,
    selection: Selection,
    geometry: Mapping[str, GeometryReadback],
) -> ValidatedExtraction:
    result = derive_records(payload, max_bytes=max_bytes, selection=selection, geometry=geometry)
    validation = check_format(result.content)
    return ValidatedExtraction(result, validation)
