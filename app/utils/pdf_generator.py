"""
PDF Generator Utility for CREST Analytics System
Generates professional PDF reports for logs, audits, and calibration data
"""

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from datetime import datetime
from typing import List, Dict, Any
import io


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
        <b>Sensor ID:</b> {sensor_id or 'All Sensors'}<br/>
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
                    str(log.get('id', '')),
                    log.get('date_time', '')[:19],  # Trim to datetime
                    log.get('user_name', 'Unknown'),
                    f"{log.get('ph', 0):.2f}",
                    f"{log.get('temperature', 0):.1f}",
                    log.get('field1', '-'),
                    log.get('mode', 'Manual')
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
                    audit.get('timestamp', '')[:19],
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
            data = [['Date', 'Sensor ID', 'Type', 'pH', 'Slope', 'Offset', 'Status']]
            
            for cal in calibrations:
                data.append([
                    cal.get('timestamp', '')[:10],
                    cal.get('sensor_id', 'N/A'),
                    cal.get('calibration_type', ''),
                    f"{cal.get('ph_value', 0):.2f}",
                    f"{cal.get('slope', 0):.2f}",
                    f"{cal.get('offset', 0):.2f}",
                    cal.get('status', 'completed')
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
