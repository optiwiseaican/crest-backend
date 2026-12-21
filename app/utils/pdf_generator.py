"""
PDF Generator Utility for CREST Analytics System
Generates professional PDF reports for logs, audits, and calibration data
"""

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.enums import TA_CENTER
from datetime import datetime
from typing import List, Dict, Any, Optional
from xml.sax.saxutils import escape
import io


def _text(value: Any, default: str = '-', max_len: Optional[int] = None) -> str:
    """Cell text that is never None and optionally truncated."""
    text = default if value is None or value == '' else str(value)
    return text[:max_len] if max_len else text


def _number(value: Any, decimals: int, default: str = '-') -> str:
    """Formatted number, or a dash when the value is missing or not numeric."""
    try:
        return f"{float(value):.{decimals}f}"
    except (TypeError, ValueError):
        return default


class PDFGenerator:
    """Generate professional PDF reports"""
    
    def __init__(self, title: str, page_size=letter):
        self.title = title
        self.page_size = page_size
        self.buffer = io.BytesIO()
        self.styles = getSampleStyleSheet()
        self._setup_custom_styles()
    
    def _setup_custom_styles(self):
        """Setup custom paragraph styles"""
        self.styles.add(ParagraphStyle(
            name='CustomTitle',
            parent=self.styles['Heading1'],
            fontSize=24,
            textColor=colors.HexColor('#1E293B'),
            spaceAfter=30,
            alignment=TA_CENTER,
            fontName='Helvetica-Bold'
        ))
        
        self.styles.add(ParagraphStyle(
            name='CustomHeading',
            parent=self.styles['Heading2'],
            fontSize=14,
            textColor=colors.HexColor('#334155'),
            spaceAfter=12,
            spaceBefore=12,
            fontName='Helvetica-Bold'
        ))
        
        self.styles.add(ParagraphStyle(
            name='CustomBody',
            parent=self.styles['Normal'],
            fontSize=10,
            textColor=colors.HexColor('#475569'),
            spaceAfter=6
        ))
    
    def _header(self, canvas, doc):
        """Add header to each page"""
        canvas.saveState()
        canvas.setFont('Helvetica-Bold', 10)
        canvas.setFillColor(colors.HexColor('#64748B'))
        canvas.drawString(inch, self.page_size[1] - 0.5 * inch, "CREST Analytics System")
        canvas.drawRightString(self.page_size[0] - inch, self.page_size[1] - 0.5 * inch, 
                               datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        canvas.restoreState()
    
    def _footer(self, canvas, doc):
        """Add footer to each page"""
        canvas.saveState()
        canvas.setFont('Helvetica', 9)
        canvas.setFillColor(colors.HexColor('#94A3B8'))
        page_num = f"Page {doc.page}"
        canvas.drawCentredString(self.page_size[0] / 2, 0.5 * inch, page_num)
        canvas.restoreState()
    
    def _page_template(self, canvas, doc):
        """Combined header and footer"""
        self._header(canvas, doc)
        self._footer(canvas, doc)
    
    def generate_logs_pdf(self, logs: List[Dict[str, Any]], sensor_id: str = None) -> bytes:
        """Generate PDF report for sensor logs"""
        doc = SimpleDocTemplate(self.buffer, pagesize=self.page_size,
                                rightMargin=inch, leftMargin=inch,
                                topMargin=1.5*inch, bottomMargin=inch)
        
        story = []
        
        # Title
        title = Paragraph(f"Sensor Logs Report", self.styles['CustomTitle'])
        story.append(title)
        story.append(Spacer(1, 0.2*inch))
        
        # Summary
        summary_text = f"""
        <b>Total Records:</b> {len(logs)}<br/>
        <b>Sensor ID:</b> {escape(str(sensor_id)) if sensor_id else 'All Sensors'}<br/>
        <b>Generated:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
        """
        summary = Paragraph(summary_text, self.styles['CustomBody'])
        story.append(summary)
        story.append(Spacer(1, 0.3*inch))
        
        # Table
        if logs:
            # Table header
            data = [['ID', 'Date/Time', 'User', 'pH', 'Temp (°C)', 'Batch', 'Mode']]
            
            # Table rows
            for log in logs:
                data.append([
                    _text(log.get('id'), ''),
                    _text(log.get('date_time'), '', 19).replace('T', ' '),
                    _text(log.get('user_name'), 'Unknown', 24),
                    _number(log.get('ph'), 2),
                    _number(log.get('temperature'), 1),
                    _text(log.get('field1'), '-', 24),
                    _text(log.get('mode'), 'Manual')
                ])
            
            # Create table
            table = Table(data, repeatRows=1)
            table.setStyle(TableStyle([
                # Header style
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2563EB')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, 0), 10),
                ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
                ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
                
                # Data rows style
                ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
                ('FONTSIZE', (0, 1), (-1, -1), 9),
                ('ALIGN', (0, 1), (-1, -1), 'LEFT'),
                ('ALIGN', (3, 1), (4, -1), 'RIGHT'),  # Align numbers right
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#E2E8F0')),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
                ('TOPPADDING', (0, 1), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
            ]))
            
            story.append(table)
        else:
            no_data = Paragraph("No data available", self.styles['CustomBody'])
            story.append(no_data)
        
        # Build PDF
        doc.build(story, onFirstPage=self._page_template, onLaterPages=self._page_template)
        
        pdf_bytes = self.buffer.getvalue()
        self.buffer.close()
        return pdf_bytes
    
    def generate_audit_pdf(self, audits: List[Dict[str, Any]]) -> bytes:
        """Generate PDF report for audit trail"""
        doc = SimpleDocTemplate(self.buffer, pagesize=self.page_size,
                                rightMargin=inch, leftMargin=inch,
                                topMargin=1.5*inch, bottomMargin=inch)
        
        story = []
        
        # Title
        title = Paragraph("Audit Trail Report", self.styles['CustomTitle'])
        story.append(title)
        story.append(Spacer(1, 0.2*inch))
        
        # Summary
        summary_text = f"""
        <b>Total Audit Records:</b> {len(audits)}<br/>
        <b>Generated:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
        """
        summary = Paragraph(summary_text, self.styles['CustomBody'])
        story.append(summary)
        story.append(Spacer(1, 0.3*inch))
        
        # Table
        if audits:
            data = [['Timestamp', 'User', 'Action', 'Entity', 'Status']]
            
            for audit in audits:
                data.append([
                    _text(audit.get('timestamp'), '', 19),
                    audit.get('user_name', 'System'),
                    audit.get('action', ''),
                    audit.get('entity_type', ''),
                    audit.get('status', 'success')
                ])
            
            table = Table(data, repeatRows=1, colWidths=[2*inch, 1.5*inch, 1.5*inch, 1*inch, 1*inch])
            table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2563EB')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, 0), 10),
                ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
                ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
                ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
                ('FONTSIZE', (0, 1), (-1, -1), 9),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#E2E8F0')),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
                ('TOPPADDING', (0, 1), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
            ]))
            
            story.append(table)
        else:
            no_data = Paragraph("No audit records available", self.styles['CustomBody'])
            story.append(no_data)
        
        doc.build(story, onFirstPage=self._page_template, onLaterPages=self._page_template)
        
        pdf_bytes = self.buffer.getvalue()
        self.buffer.close()
        return pdf_bytes
    
    def generate_calibration_pdf(self, calibrations: List[Dict[str, Any]]) -> bytes:
        """Generate PDF report for calibration history"""
        doc = SimpleDocTemplate(self.buffer, pagesize=self.page_size,
                                rightMargin=inch, leftMargin=inch,
                                topMargin=1.5*inch, bottomMargin=inch)
        
        story = []
        
        # Title
        title = Paragraph("Calibration History Report", self.styles['CustomTitle'])
        story.append(title)
        story.append(Spacer(1, 0.2*inch))
        
        # Summary
        summary_text = f"""
        <b>Total Calibrations:</b> {len(calibrations)}<br/>
        <b>Generated:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
        """
        summary = Paragraph(summary_text, self.styles['CustomBody'])
        story.append(summary)
        story.append(Spacer(1, 0.3*inch))
        
        # Table
        if calibrations:
            data = [['Date', 'Sensor ID', 'Type', 'Temp (°C)', 'Slope (%)', 'Result', 'Performed by']]

            for cal in calibrations:
                data.append([
                    _text(cal.get('timestamp'), '', 16),
                    _text(cal.get('sensor_id'), 'N/A'),
                    _text(cal.get('calibration_type'), ''),
                    _number(cal.get('temperature'), 1),
                    _number(cal.get('slope'), 1),
                    _text(cal.get('slope_status'), '-'),
                    _text(cal.get('performed_by'), '-', 24)
                ])
            
            table = Table(data, repeatRows=1)
            table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#2563EB')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, 0), 10),
                ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
                ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
                ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
                ('FONTSIZE', (0, 1), (-1, -1), 9),
                ('ALIGN', (3, 1), (5, -1), 'RIGHT'),
                ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#E2E8F0')),
                ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F8FAFC')]),
                ('TOPPADDING', (0, 1), (-1, -1), 6),
                ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
            ]))
            
            story.append(table)
        else:
            no_data = Paragraph("No calibration records available", self.styles['CustomBody'])
            story.append(no_data)
        
        doc.build(story, onFirstPage=self._page_template, onLaterPages=self._page_template)
        
        pdf_bytes = self.buffer.getvalue()
        self.buffer.close()
        return pdf_bytes
