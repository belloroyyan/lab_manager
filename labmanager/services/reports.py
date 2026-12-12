"""PDF report generation (fpdf2).

The old summary printed claims the program never measured ("100% Antivirus
compliance", "N systems require a reboot") and labelled the number of devices
that RESPONDED as "Offline".  The summary below only states what was measured.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fpdf import FPDF

from ..logs import get_logger

log = get_logger("Report")
NAVY = (26, 54, 93)
STATUS_COLOURS = {"CRITICAL": (211, 47, 47), "WARNING": (245, 124, 0), "HEALTHY": (56, 142, 60)}


def _s(value) -> str:
    """The built-in PDF fonts only know Latin-1; replace anything else instead of crashing."""
    return str(value).encode("latin-1", "replace").decode("latin-1")


class LabReportPDF(FPDF):
    def __init__(self, lab_name: str, generated: str):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.lab_name, self.generated = lab_name, generated

    def header(self) -> None:
        self.set_fill_color(*NAVY)
        self.rect(0, 0, 210, 36, "F")
        self.set_font("Helvetica", "B", 18)
        self.set_text_color(255, 255, 255)
        self.set_y(8)
        self.cell(0, 10, "LAB MANAGER CENTRAL REPORT", new_x="LMARGIN", new_y="NEXT", align="C")
        self.set_font("Helvetica", "", 10)
        self.cell(0, 5, _s(f"Generated: {self.generated} | Scope: {self.lab_name}"),
                  new_x="LMARGIN", new_y="NEXT", align="C")
        self.set_y(42)

    def footer(self) -> None:
        self.set_y(-15)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(128, 128, 128)
        self.cell(0, 10, f"Page {self.page_no()}/{{nb}} - Confidential IT infrastructure data", align="C")


def _heading(pdf: FPDF, text: str) -> None:
    pdf.set_font("Helvetica", "B", 14)
    pdf.set_text_color(*NAVY)
    pdf.cell(0, 10, _s(text), new_x="LMARGIN", new_y="NEXT")
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(3)


def create_lab_report(report: dict, out_dir: Path, lab_name: str = "Lab") -> Path:
    generated = report.get("generated_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pdf = LabReportPDF(lab_name, generated)
    pdf.alias_nb_pages()
    pdf.set_auto_page_break(True, margin=18)
    pdf.add_page()

    _heading(pdf, "1. Summary")
    pdf.set_fill_color(240, 244, 248)
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("Helvetica", "", 11)
    summary = (f"- Devices found on the LAN: {report.get('scanned', 0)}\n"
               f"- Devices that reported telemetry: {report.get('responded', 0)}\n"
               f"- Devices with no agent response: {report.get('no_response', 0)}\n"
               f"- Critical flags: {report.get('critical', 0)}   Warnings: {report.get('warnings', 0)}")
    pdf.multi_cell(0, 7, _s(summary), border=1, fill=True)
    pdf.ln(6)

    _heading(pdf, "2. Asset inventory")
    devices = report.get("devices", [])
    if not devices:
        pdf.set_font("Helvetica", "I", 10)
        pdf.cell(0, 8, "No devices reported telemetry.", new_x="LMARGIN", new_y="NEXT")
    for dev in devices:
        if pdf.get_y() > 235:
            pdf.add_page()
        status = dev.get("status", "N/A")
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_fill_color(*STATUS_COLOURS.get(status, (67, 133, 133)))
        pdf.set_text_color(255, 255, 255)
        pdf.cell(32, 7, _s(f" [{status}]"), fill=True)
        pdf.set_fill_color(230, 235, 240)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(0, 7, _s(f" Host: {dev.get('agent_id', 'N/A')}   |   Bench: {dev.get('bench', 'N/A')}"),
                 fill=True, new_x="LMARGIN", new_y="NEXT")
        storage = [f"{d.get('device', '?')}: {d.get('total_gb', '?')} GB total, {d.get('free_gb', '?')} GB free "
                   f"({d.get('used_percent', '?')}% used)" for d in dev.get("storage", [])] or ["No storage info"]
        notes = dev.get("note") or ["No notes"]
        lines = [f"IP: {dev.get('ip_on_lan', 'N/A')}   MAC: {dev.get('mac_address', 'N/A')}",
                 f"Processor: {dev.get('cpu_name', 'N/A')} ({dev.get('cores_physical', '?')} cores / "
                 f"{dev.get('cores_logical', '?')} threads)",
                 f"RAM: {dev.get('ram_total_gb', '?')} GB ({dev.get('ram_used_percent', '?')}% used)",
                 *[f"Disk {s}" for s in storage],
                 f"OS: {dev.get('platform', '')} {dev.get('release', '')} (v{dev.get('version', 'N/A')}), "
                 f"uptime {dev.get('uptime', '?')}",
                 *[f"Note: {n}" for n in notes]]
        pdf.set_font("Helvetica", "", 10)
        pdf.set_x(15)
        pdf.multi_cell(0, 6, _s("\n".join(lines)), border="L")
        pdf.ln(5)

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"Lab_Report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    pdf.output(str(path))
    log.info("SUCCESS: PDF report generated: %s", path)
    return path
