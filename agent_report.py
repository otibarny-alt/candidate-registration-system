"""Generate and email a private candidate agent coverage report."""
from datetime import datetime
from email.message import EmailMessage
from io import BytesIO
import os
import smtplib
import ssl
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas


def build_pdf(candidate_name, contest, stations, assignments):
    buffer = BytesIO()
    width, height = landscape(A4)
    report = canvas.Canvas(buffer, pagesize=(width, height), pageCompression=1)
    report.setTitle("Candidate Agent Coverage")
    by_station = {row["station_key"]: row for row in assignments}
    coverage = sorted(stations.items(), key=lambda item: (
        *(item[1]["labels"][field].casefold() for field in ("county", "constituency", "ward")),
        item[1]["name"].casefold(), item[0],
    ))
    authorized = [(station, by_station[key]) for key, station in coverage
                  if key in by_station and by_station[key]["authorized"]]
    gaps = [(station, by_station.get(key)) for key, station in coverage
            if key not in by_station or not by_station[key]["authorized"]]
    generated = datetime.now(ZoneInfo("Africa/Nairobi")).strftime("%d %b %Y, %H:%M EAT")
    margin = 36
    page = 0

    def start_page(section, headers, columns):
        nonlocal page
        if page:
            report.showPage()
        page += 1
        report.setFillColor(colors.HexColor("#162434"))
        report.setFont("Helvetica-Bold", 19)
        report.drawString(margin, height - 40, "Candidate Agent Coverage")
        report.setFont("Helvetica", 10)
        report.drawString(margin, height - 58, f"{candidate_name}  |  {contest}")
        report.drawString(margin, height - 75,
                          f"{len(coverage):,} stations  |  {len(authorized):,} with authorized agents  |  {len(gaps):,} without")
        report.setFont("Helvetica-Bold", 13)
        report.drawString(margin, height - 101, section)
        report.setFillColor(colors.HexColor("#e8eef4"))
        report.rect(margin, height - 128, sum(columns), 21, fill=1, stroke=0)
        report.setFillColor(colors.HexColor("#162434"))
        report.setFont("Helvetica-Bold", 9)
        x = margin
        for label, size in zip(headers, columns):
            report.drawString(x + 5, height - 120, label)
            x += size
        report.setFont("Helvetica", 8)
        report.drawString(margin, 22, "Private candidate report  |  " + generated)
        report.drawRightString(width - margin, 22, f"Page {page}")
        return height - 128

    def draw_section(section, headers, columns, rows):
        y = start_page(section, headers, columns)
        if not rows:
            report.setFont("Helvetica", 10)
            report.drawString(margin + 5, y - 17, "No stations in this section.")
        for index, values in enumerate(rows):
            lines = [simpleSplit(str(value or ""), "Helvetica", 9, column - 10) or [""]
                     for value, column in zip(values, columns)]
            row_height = max(map(len, lines))*11 + 8
            if y - row_height < 38:
                y = start_page(section, headers, columns)
            if index % 2 == 0:
                report.setFillColor(colors.HexColor("#f6f8fa"))
                report.rect(margin, y-row_height, sum(columns), row_height, fill=1, stroke=0)
            report.setFillColor(colors.HexColor("#162434"))
            report.setFont("Helvetica", 9)
            x = margin
            for cell, column in zip(lines, columns):
                for line, value in enumerate(cell):
                    report.drawString(x + 5, y - 13 - 11*line, value)
                x += column
            y -= row_height

    def location(station):
        labels=station["labels"]
        return station["name"], labels["ward"], labels["constituency"], labels["county"]

    draw_section("Stations with authorized agents",
                 ("Polling Station","Ward","Constituency","County","Agent","National ID","Telephone"),
                 (166,92,105,84,150,70,100),
                 [(*location(station), agent["full_name"],agent["national_id"],agent["phone"])
                  for station, agent in authorized])
    draw_section("Stations without authorized agents",
                 ("Polling Station","Ward","Constituency","County","Status"),
                 (215,130,155,122,145),
                 [(*location(station), "Verification required" if agent else "Unassigned")
                  for station, agent in gaps])
    report.save()
    return buffer.getvalue()


def email_pdf(recipient, pdf):
    host = os.getenv("SMTP_HOST", "").strip()
    username = os.getenv("SMTP_USERNAME", "").strip()
    sender = os.getenv("SMTP_FROM_EMAIL", username).strip()
    if not host or not sender:
        raise RuntimeError("Agent report email is not configured. Ask an administrator to check the mail settings.")
    implicit_tls = os.getenv("SMTP_USE_SSL", "").strip().lower() in {"1","true","yes"}
    port = int(os.getenv("SMTP_PORT") or (465 if implicit_tls else 587))
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = "Your candidate agent coverage report"
    message.set_content("The attached report lists your authorized agents and polling stations that still need an authorized agent.")
    message.add_attachment(pdf, maintype="application", subtype="pdf", filename="Candidate_Agent_Coverage.pdf")
    context = ssl.create_default_context()
    if implicit_tls:
        client = smtplib.SMTP_SSL(host, port, timeout=12, context=context)
    else:
        client = smtplib.SMTP(host, port, timeout=12)
    with client as server:
        if not implicit_tls:
            server.starttls(context=context)
        if username:
            server.login(username, os.getenv("SMTP_PASSWORD", ""))
        server.send_message(message)
