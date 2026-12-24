
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)


NAVY = colors.HexColor("#263746")
LIGHT_BLUE = colors.HexColor("#EAF0F5")
LIGHT_GREY = colors.HexColor("#F3F5F7")
DARK_GREY = colors.HexColor("#596773")
WHITE = colors.white
GRID = colors.HexColor("#D5DCE2")


class PDFBase:

    @staticmethod
    def _paragraph(value, style):
        return Paragraph(escape(str(value)), style)

    def build(
        self,
        filename,
        title,
        rows,
        headers,
        landscape_mode=False,
        subtitle=None,
        summary_metrics=None,
        summary_details=None,
        system_status=None,
        diagnostics=None,
    ):
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)

        page_size = landscape(A4) if landscape_mode else A4

        document = SimpleDocTemplate(
            str(path),
            pagesize=page_size,
            rightMargin=12 * mm,
            leftMargin=12 * mm,
            topMargin=12 * mm,
            bottomMargin=12 * mm,
        )

        styles = getSampleStyleSheet()

        metric_value_style = ParagraphStyle(
            "MetricValue",
            parent=styles["Heading1"],
            fontSize=23,
            leading=27,
            textColor=NAVY,
            alignment=1,
        )

        metric_label_style = ParagraphStyle(
            "MetricLabel",
            parent=styles["Normal"],
            fontSize=8,
            leading=11,
            textColor=DARK_GREY,
            alignment=1,
        )

        cell_style = ParagraphStyle(
            "ReportCell",
            parent=styles["Normal"],
            fontSize=8,
            leading=10,
        )

        header_style = ParagraphStyle(
            "ReportHeader",
            parent=styles["Normal"],
            fontSize=8,
            leading=10,
            textColor=WHITE,
            alignment=1,
        )

        section_style = styles["Heading2"]

        content = [
            Paragraph(escape(title), styles["Title"]),
            Spacer(1, 2 * mm),
        ]

        if subtitle:
            content.append(
                Paragraph(escape(subtitle), styles["Normal"])
            )
            content.append(Spacer(1, 6 * mm))

        # Four prominent summary metric cards.
        if summary_metrics:
            cards = []

            for label, value in summary_metrics:
                card = Table(
                    [
                        [self._paragraph(value, metric_value_style)],
                        [self._paragraph(label, metric_label_style)],
                    ],
                )

                card.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), LIGHT_BLUE),
                    ("BOX", (0, 0), (-1, -1), 0.6, GRID),
                    ("TOPPADDING", (0, 0), (-1, -1), 8),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                    ("LEFTPADDING", (0, 0), (-1, -1), 5),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ]))

                cards.append(card)

            metric_table = Table(
                [cards],
                colWidths=[
                    document.width / len(cards)
                ] * len(cards),
            )

            metric_table.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]))

            content.extend([
                Paragraph("Scan Summary", section_style),
                Spacer(1, 2 * mm),
                metric_table,
                Spacer(1, 4 * mm),
            ])

        # Additional scan counts.
        if summary_details:
            detail_rows = []

            for label, value in summary_details:
                detail_rows.append([
                    self._paragraph(label, cell_style),
                    self._paragraph(value, cell_style),
                ])

            details_table = Table(
                detail_rows,
                colWidths=[
                    document.width * 0.65,
                    document.width * 0.35,
                ],
                hAlign="LEFT",
            )

            details_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), LIGHT_GREY),
                ("GRID", (0, 0), (-1, -1), 0.3, GRID),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("PADDING", (0, 0), (-1, -1), 5),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]))

            content.extend([
                details_table,
                Spacer(1, 6 * mm),
            ])

        # Qualified opportunities.
        content.extend([
            Paragraph("Qualified Opportunities", section_style),
            Spacer(1, 2 * mm),
        ])

        table_headers = [
            self._paragraph(header, header_style)
            for header in headers
        ]

        table_rows = [table_headers]

        for row in rows:
            table_rows.append([
                self._paragraph(value, cell_style)
                for value in row
            ])

        if not rows:
            empty_row = [
                self._paragraph("No qualified opportunities found.", cell_style)
            ]
            empty_row.extend(
                [self._paragraph("", cell_style)]
                * (len(headers) - 1)
            )
            table_rows.append(empty_row)

        opportunity_table = Table(
            table_rows,
            repeatRows=1,
            hAlign="LEFT",
        )

        opportunity_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), NAVY),
            ("GRID", (0, 0), (-1, -1), 0.4, GRID),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [
                WHITE,
                LIGHT_GREY,
            ]),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("PADDING", (0, 0), (-1, -1), 6),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))

        if not rows:
            opportunity_table.setStyle(TableStyle([
                ("SPAN", (0, 1), (-1, 1)),
                ("ALIGN", (0, 1), (-1, 1), "CENTER"),
            ]))

        content.append(opportunity_table)

        # System status.
        if system_status:
            content.extend([
                Spacer(1, 7 * mm),
                Paragraph("System Status", section_style),
                Spacer(1, 2 * mm),
            ])

            status_rows = [
                [
                    self._paragraph(label, cell_style),
                    self._paragraph(value, cell_style),
                ]
                for label, value in system_status
            ]

            status_table = Table(
                status_rows,
                colWidths=[
                    document.width * 0.65,
                    document.width * 0.35,
                ],
            )

            status_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), LIGHT_GREY),
                ("GRID", (0, 0), (-1, -1), 0.3, GRID),
                ("PADDING", (0, 0), (-1, -1), 5),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]))

            content.append(status_table)

        # Diagnostics note.
        if diagnostics:
            content.extend([
                Spacer(1, 5 * mm),
                Paragraph("Diagnostics", section_style),
                Spacer(1, 2 * mm),
                Paragraph(
                    escape(diagnostics),
                    styles["Normal"],
                ),
            ])

        document.build(content)

        return str(path)
