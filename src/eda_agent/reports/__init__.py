"""离线证据报告引擎（单文件 HTML + 纯 Python 内联 SVG + 结构化 JSON，原样展示执行器判定）。"""

from .renderer import (
    EvidenceReportInput,
    ReportArtifacts,
    render_html_report,
    render_json_bundle,
    write_report_bundle,
)
from .svg import render_pcb_layout_svg

__all__ = [
    "EvidenceReportInput",
    "ReportArtifacts",
    "render_html_report",
    "render_json_bundle",
    "render_pcb_layout_svg",
    "write_report_bundle",
]
