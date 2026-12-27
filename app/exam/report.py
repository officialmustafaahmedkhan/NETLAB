"""Reusable, NETLAB-branded PDF report template.

Every question is rendered from the evidence record, not from a sample: all
device histories and every output line are emitted as flowables so ReportLab
splits them over as many pages as needed.  The same template builds the
provisional preview, individual question reports and the consolidated report.
"""

from __future__ import annotations

import html
import textwrap
from datetime import datetime, timezone
from io import BytesIO
from typing import Any

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    Image,
    PageBreak,
    Paragraph,
    Preformatted,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .render import decode_png_base64

NAVY = colors.HexColor("#0d1220")
TEAL = colors.HexColor("#2cd4bf")
INK = colors.HexColor("#182338")
MUTED = colors.HexColor("#63748f")
LIGHT = colors.HexColor("#eef3f8")

_styles = getSampleStyleSheet()
S_TITLE = ParagraphStyle(
    "NETLABTitle", parent=_styles["Title"], fontName="Helvetica-Bold",
    fontSize=20, leading=24, textColor=NAVY, alignment=TA_LEFT, spaceAfter=2,
)
S_SUB = ParagraphStyle(
    "NETLABSub", parent=_styles["Normal"], fontName="Helvetica",
    fontSize=9.5, leading=13, textColor=MUTED,
)
S_H2 = ParagraphStyle(
    "NETLABH2", parent=_styles["Heading2"], fontName="Helvetica-Bold",
    fontSize=13, leading=17, textColor=NAVY, spaceBefore=10, spaceAfter=5,
)
S_H3 = ParagraphStyle(
    "NETLABH3", parent=_styles["Heading3"], fontName="Helvetica-Bold",
    fontSize=10.5, leading=14, textColor=TEAL, spaceBefore=8, spaceAfter=3,
)
S_BODY = ParagraphStyle(
    "NETLABBody", parent=_styles["BodyText"], fontName="Helvetica",
    fontSize=9.5, leading=13.5, textColor=INK,
)
S_SMALL = ParagraphStyle(
    "NETLABSmall", parent=_styles["BodyText"], fontName="Helvetica",
    fontSize=8.4, leading=11.5, textColor=MUTED,
)
S_CMD = ParagraphStyle(
    "NETLABCommand", parent=_styles["BodyText"], fontName="Helvetica-Bold",
    fontSize=8.8, leading=12, textColor=INK,
)
S_OUT = ParagraphStyle(
    "NETLABOutput", parent=_styles["Code"], fontName="Courier",
    fontSize=7.6, leading=9.6, textColor=INK, leftIndent=8,
    backColor=LIGHT, borderPadding=4, spaceAfter=4,
)
S_INSTR = ParagraphStyle(
    "NETLABInstructions", parent=S_BODY, leftIndent=8, borderPadding=6,
    backColor=LIGHT,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _page_decor(title: str, note: str):
    def draw(canvas, doc):
        canvas.saveState()
        w, h = A4
        canvas.setFillColor(NAVY)
        canvas.rect(0, h - 16 * mm, w, 16 * mm, fill=1, stroke=0)
        canvas.setFillColor(TEAL)
        canvas.rect(0, h - 16 * mm, 3.2 * mm, 16 * mm, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        canvas.setFont("Helvetica-Bold", 12)
        canvas.drawString(16 * mm, h - 10.5 * mm, "NETLAB")
        canvas.setFont("Helvetica", 8)
        canvas.drawRightString(w - 16 * mm, h - 10.5 * mm, "Automatic Examination Evidence Report")
        canvas.setStrokeColor(colors.HexColor("#d7e0ea"))
        canvas.line(16 * mm, 13 * mm, w - 16 * mm, 13 * mm)
        canvas.setFillColor(MUTED)
        canvas.setFont("Helvetica", 7.6)
        canvas.drawString(16 * mm, 8.5 * mm, note)
        canvas.drawCentredString(w / 2, 8.5 * mm, html.escape(title[:90]))
        canvas.drawRightString(w - 16 * mm, 8.5 * mm, f"Page {doc.page}")
        canvas.restoreState()
    return draw


def _meta_table(rows: list[tuple[str, str]]) -> Table:
    data = [[Paragraph(f"<b>{html.escape(k)}</b>", S_SMALL), Paragraph(html.escape(str(v)), S_SMALL)]
            for k, v in rows]
    t = Table(data, colWidths=[38 * mm, 130 * mm], hAlign="LEFT")
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("BACKGROUND", (0, 0), (0, -1), LIGHT),
        ("LINEBELOW", (0, 0), (-1, -1), 0.35, colors.HexColor("#d7e0ea")),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    return t


def _output_flowables(output: str) -> list:
    """Emit every output line; wrap long lines without dropping any content."""
    if not output:
        return [Preformatted("(no output)", S_OUT)]
    lines: list[str] = []
    for raw in str(output).splitlines() or [str(output)]:
        if len(raw) <= 112:
            lines.append(raw.rstrip())
            continue
        lines.extend(textwrap.wrap(raw, 112, replace_whitespace=False,
                                   drop_whitespace=False) or [""])
    return [Preformatted("\n".join(lines) or "(no output)", S_OUT)]


def question_story(data: dict[str, Any], *, index: int = 1, provisional: bool = False) -> list:
    """Flowables for one question's complete evidence record."""
    story: list = []
    status = "PROVISIONAL PREVIEW" if provisional else "FINAL SUBMISSION"
    story.append(Paragraph(f"Question {index} — {html.escape(str(data.get('questionTitle') or data.get('questionId', '')))}", S_H2))
    story.append(HRFlowable(width="100%", thickness=0.8, color=TEAL, spaceAfter=6))
    story.append(_meta_table([
        ("Student", f"{data.get('studentName') or ''} ({data.get('studentId') or ''})"),
        ("Examination", f"{data.get('examTitle') or data.get('examId') or ''} ({data.get('examId') or ''})"),
        ("Course", str(data.get('courseId') or "")),
        ("Question", f"{data.get('questionId') or ''} — {data.get('questionTitle') or ''}"),
        ("Assigned topology", str(data.get('assignedTopologyName') or "See editable project artifact")),
        ("Status", status),
        ("Submitted at", str(data.get('submittedAt') or _now())),
        ("Evidence SHA-256", str((data.get('integrity') or {}).get('evidenceSha256') or "-")),
    ]))

    story.append(Paragraph("Question instructions", S_H3))
    instructions = str(data.get("questionInstructions") or "No instructions were supplied for this question.")
    for line in instructions.splitlines() or [instructions]:
        story.append(Paragraph(html.escape(line) or "&nbsp;", S_INSTR))

    story.append(Paragraph("Topology screenshot", S_H3))
    png = decode_png_base64(data.get("pngBase64"))
    if png:
        try:
            from PIL import Image as PILImage

            with PILImage.open(BytesIO(png)) as im:
                iw, ih = im.size
            scale = min(470.0 / iw, 250.0 / ih, 1.0)
            story.append(Image(BytesIO(png), width=iw * scale, height=ih * scale))
        except Exception:
            story.append(Paragraph("Screenshot could not be embedded; original PNG is in the submission package.", S_SMALL))
    else:
        story.append(Paragraph("No PNG was captured for this snapshot.", S_SMALL))

    snapshots = data.get("snapshots") or []
    if snapshots:
        story.append(Paragraph(
            f"Topology versions: {len(snapshots)} · latest version {snapshots[-1].get('version', len(snapshots))} "
            f"· {len(snapshots[-1].get('devices', []))} devices · {len(snapshots[-1].get('connections', []))} links",
            S_SMALL,
        ))
        devices = snapshots[-1].get("devices") or []
        if devices:
            story.append(Paragraph(
                "Devices: " + html.escape(", ".join(
                    f"{d.get('name')} [{d.get('kind')}/{d.get('deviceId')}]" for d in devices
                )),
                S_SMALL,
            ))
        connections = snapshots[-1].get("connections") or []
        if connections:
            story.append(Paragraph("Connections:", S_H3))
            for c in connections:
                story.append(Paragraph(
                    html.escape(
                        f"{c.get('sourceDevice')} {c.get('sourceInterface')} ↔ "
                        f"{c.get('destinationDevice')} {c.get('destinationInterface')} "
                        f"({c.get('cableType')}, {c.get('status')})"
                    ),
                    S_SMALL,
                ))

    story.append(Paragraph("Device-wise command history", S_H3))
    histories = data.get("commandHistories") or {}
    if not histories:
        story.append(Paragraph("No commands were executed for this question.", S_BODY))
    for name in sorted(histories):
        hist = histories[name]
        commands = hist.get("commands") or []
        story.append(Paragraph(
            f"{html.escape(hist.get('historyName') or name + '_Command_History')} "
            f"— {html.escape(str(hist.get('deviceKind') or 'device'))} · {len(commands)} command(s)",
            S_CMD,
        ))
        for entry in commands:
            story.append(Paragraph(
                f"<font color='#63748f'>{html.escape(str(entry.get('timestamp') or ''))}</font> "
                f"<b>{html.escape(str(entry.get('command') or ''))}</b>",
                S_SMALL,
            ))
            story.extend(_output_flowables(str(entry.get("output") or "")))
    return story


def _render(title: str, note: str, story: list) -> bytes:
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4, title=title, author="NETLAB",
        subject="Automatic examination evidence report",
        leftMargin=16 * mm, rightMargin=16 * mm,
        topMargin=22 * mm, bottomMargin=17 * mm,
    )
    doc.build(story, onFirstPage=_page_decor(title, note),
              onLaterPages=_page_decor(title, note))
    return buf.getvalue()


def build_question_pdf(data: dict[str, Any], *, provisional: bool = False) -> bytes:
    """Individual question PDF (also used for provisional preview)."""
    title = f"NETLAB — {data.get('examId', 'Exam')} / {data.get('questionId', 'Question')}"
    story = question_story(data, index=int(data.get("questionNumber") or 1), provisional=provisional)
    return _render(title, f"Question {data.get('questionId', '-')} · {data.get('studentId', '-')}", story)


def build_consolidated_pdf(exam: dict[str, Any], questions: list[dict[str, Any]]) -> bytes:
    """One PDF covering every finalized question of an examination."""
    title = f"NETLAB — Consolidated examination report — {exam.get('examId', '')}"
    story: list = [
        Paragraph("Consolidated Examination Evidence Report", S_TITLE),
        Paragraph("NETLAB · automatic, immutable examination evidence", S_SUB),
        Spacer(1, 8),
        _meta_table([
            ("Examination", f"{exam.get('title') or ''} ({exam.get('examId') or ''})"),
            ("Student", f"{exam.get('studentName') or ''} ({exam.get('studentId') or ''})"),
            ("Course", str(exam.get('courseId') or '')),
            ("Questions", str(len(questions))),
            ("Generated at", _now()),
        ]),
        Spacer(1, 10),
        Paragraph("Questions in this report", S_H3),
    ]
    for i, q in enumerate(questions, 1):
        story.append(Paragraph(
            f"{i}. {html.escape(str(q.get('questionTitle') or q.get('questionId')))} "
            f"— submitted {html.escape(str(q.get('submittedAt') or ''))}",
            S_BODY,
        ))
    for i, q in enumerate(questions, 1):
        story.append(PageBreak())
        story.extend(question_story(q, index=i))
    return _render(title, f"Exam {exam.get('examId', '-')} · {exam.get('studentId', '-')}", story)
