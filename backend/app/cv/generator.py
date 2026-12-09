from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
from xml.sax.saxutils import escape

CV = dict[str, Any]
_MONTHS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]


def format_date(value: str | None) -> str:
    if value is None:
        return "Aujourd'hui"
    parts = value.split("-")
    if len(parts) == 2:
        return f"{_MONTHS[int(parts[1]) - 1]} {parts[0]}"
    return value


def render_pdf(cv: CV, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    base = getSampleStyleSheet()
    name = ParagraphStyle("name", parent=base["Title"], fontSize=20, spaceAfter=2, alignment=0)
    sub = ParagraphStyle("sub", parent=base["Normal"], fontSize=9, textColor=colors.HexColor("#444444"))
    h = ParagraphStyle("h", parent=base["Heading2"], fontSize=12, spaceBefore=10, spaceAfter=4,
                       textColor=colors.HexColor("#1a3c6e"))
    body = ParagraphStyle("body", parent=base["Normal"], fontSize=9.5, leading=12)
    bullet = ParagraphStyle("bullet", parent=body, leftIndent=12, bulletIndent=2)

    p = cv["profile"]
    links = p["links"]
    story: list[Any] = [
        Paragraph(escape(p["full_name"]), name),
        Paragraph(escape(p["title"]), sub),
        Paragraph(escape(" · ".join([p["location"], p["phone"], p["email"]])), sub),
        Paragraph(escape(" · ".join([links["linkedin"], links["github"], links["portfolio"]])), sub),
        Paragraph("Profil", h),
        Paragraph(escape(p["summary"]), body),
        Paragraph("Compétences", h),
    ]
    for cat in cv["skills"]:
        items = ", ".join(i["name"] for i in cat["items"])
        story.append(Paragraph(f"<b>{escape(cat['category'])} :</b> {escape(items)}", body))

    story.append(Paragraph("Expérience professionnelle", h))
    for exp in cv["experiences"]:
        client = f" (client : {exp['client']})" if exp.get("client") else ""
        head = f"<b>{escape(exp['role'])}</b> — {escape(exp['company'])}{escape(client)}"
        story.append(Paragraph(head, body))
        period = f"{format_date(exp['start_date'])} – {format_date(exp['end_date'])} · {exp['location']}"
        story.append(Paragraph(escape(period), sub))
        for ach in exp["achievements"]:
            story.append(Paragraph(escape(ach["text"]), bullet, bulletText="•"))
        story.append(Spacer(1, 4))

    story.append(Paragraph("Formation", h))
    for ed in cv["education"]:
        mention = f" ({ed['distinction']})" if ed.get("distinction") else ""
        story.append(Paragraph(
            f"<b>{escape(ed['start_date'])} – {escape(ed['end_date'])}</b> : "
            f"{escape(ed['degree'])}{escape(mention)} — {escape(ed['institution'])}", body))

    story.append(Paragraph("Langues", h))
    story.append(Paragraph(escape(" · ".join(f"{l['name']} ({l['level']})" for l in cv["languages"])), body))

    doc = SimpleDocTemplate(str(dest), pagesize=A4, leftMargin=1.8 * cm, rightMargin=1.8 * cm,
                            topMargin=1.5 * cm, bottomMargin=1.5 * cm,
                            title=f"CV {p['full_name']}", author=p["full_name"])
    doc.build(story)
    return dest
