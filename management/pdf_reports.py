import io
from django.template import TemplateDoesNotExist
from django.template.loader import render_to_string
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

try:
    from weasyprint import HTML
    WEASYPRINT_AVAILABLE = True
except ImportError:
    WEASYPRINT_AVAILABLE = False

DEFAULT_PDF_TEMPLATE = "management/pdf/generic_report_pdf.html"


def render_report_pdf(
    request,
    *,
    template_name: str,
    context: dict,
    title: str,
    subtitle: str = "",
    headers: list[str] | None = None,
    rows: list[list[str]] | None = None,
    orientation: str = "portrait",
) -> bytes:
    """Render a report PDF via WeasyPrint, falling back to a generic template or ReportLab."""
    enriched_context = {
        **context,
        "title": title,
        "subtitle": subtitle,
        "headers": headers,
        "rows": rows,
        "generated_at": timezone.localtime(),
        "is_pdf": True,
        "orientation": orientation,
    }

    if WEASYPRINT_AVAILABLE:
        try:
            html = render_to_string(template_name, enriched_context, request=request)
        except TemplateDoesNotExist:
            html = render_to_string(DEFAULT_PDF_TEMPLATE, enriched_context, request=request)

        base_url = request.build_absolute_uri("/") if request else None
        return HTML(string=html, base_url=base_url).write_pdf()

    # Pure-Python ReportLab fallback for environments without Pango/Cairo/WeasyPrint
    buf = io.BytesIO()
    page_size = landscape(A4) if orientation == "landscape" else A4
    doc = SimpleDocTemplate(
        buf,
        pagesize=page_size,
        rightMargin=28,
        leftMargin=28,
        topMargin=32,
        bottomMargin=32,
        title=title,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=14,
        textColor=colors.HexColor("#0f172a"),
    )
    sub_style = ParagraphStyle(
        "ReportSub",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        textColor=colors.HexColor("#64748b"),
    )

    story = [Paragraph(title, title_style)]
    if subtitle:
        story.extend([Spacer(1, 3), Paragraph(subtitle, sub_style)])
    story.append(Spacer(1, 12))

    if headers and rows is not None:
        table_data = [headers] + rows
        col_count = len(headers)
        usable_width = page_size[0] - 56
        col_widths = [usable_width / col_count] * col_count
        tbl = Table(table_data, colWidths=col_widths, repeatRows=1)
        tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.whitesmoke),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 7.5),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("PADDING", (0, 0), (-1, -1), 4),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
        ]))
        story.append(tbl)

    doc.build(story)
    buf.seek(0)
    return buf.getvalue()