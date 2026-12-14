"""Generate and email a private candidate agent coverage report."""
from datetime import datetime
from email.message import EmailMessage
from io import BytesIO
import logging
import os
from pathlib import Path
import smtplib
import ssl
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfgen import canvas


def station_coverage(stations, assignments):
    by_station = {row["station_key"]: row for row in assignments}
    coverage = sorted(stations.items(), key=lambda item: (
        *(item[1]["labels"][field].casefold() for field in ("county", "constituency", "ward")),
        item[1]["name"].casefold(), item[0],
    ))
    authorized = [(station, by_station[key]) for key, station in coverage
                  if key in by_station and by_station[key]["authorized"]]
    return by_station, coverage, authorized


def build_pdf(candidate_name, contest, stations, assignments):
    buffer = BytesIO()
    width, height = landscape(A4)
    report = canvas.Canvas(buffer, pagesize=(width, height), pageCompression=1)
    report.setTitle("Aspirant Agent Coverage")
    by_station, coverage, authorized = station_coverage(stations, assignments)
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
        report.drawString(margin, height - 40, "Aspirant Agent Coverage")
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
        report.drawString(margin, 22, "Private aspirant report  |  " + generated)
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


def build_badges_pdf(candidate_name, contest, stations, assignments, party, *, photo=None):
    _, _, authorized = station_coverage(stations, assignments)
    if not authorized:
        raise RuntimeError("There are no authorized agents to print badges for.")

    buffer = BytesIO()
    width, height = A4
    pdf = canvas.Canvas(buffer, pagesize=A4, pageCompression=1)
    pdf.setTitle("Polling Station Agent Badges")
    margin, gap = 28, 12
    card_width = (width - 2 * margin - gap) / 2
    odm = party == "ODM"
    card_height = 184 if odm else 175

    logo = None
    necc_logo = None
    if odm:
        logo_path = Path(__file__).with_name("static") / "odm_agent_badge_logo.jpg"
        try:
            with Image.open(logo_path) as source:
                logo = ImageReader(source.crop((115, 92, 640, 660)).convert("RGB"))
        except (OSError, ValueError, Image.DecompressionBombError):
            logging.getLogger(__name__).warning("ODM badge logo unavailable: %s", logo_path.name)
        necc_path = logo_path.with_name("necc_agent_badge_logo.png")
        try:
            with Image.open(necc_path) as source:
                necc_logo = ImageReader(source.convert("RGBA"))
        except (OSError, ValueError, Image.DecompressionBombError):
            logging.getLogger(__name__).warning("NECC badge logo unavailable: %s", necc_path.name)
    portrait = None
    if photo:
        try:
            with Image.open(BytesIO(photo)) as source:
                portrait = ImageReader(ImageOps.fit(ImageOps.exif_transpose(source).convert("RGB"),
                                                    (180, 225)))
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    blue = colors.HexColor("#082962" if odm else "#172433")
    bright_blue = colors.HexColor("#1453A0")
    gold = colors.HexColor("#FFB52F")
    orange = colors.HexColor("#F76C08")

    def write(text, x, y, size, bold=False, max_lines=1, available=None, centered=False):
        font = "Helvetica-Bold" if bold else "Helvetica"
        available = available if available is not None else card_width - 24
        lines = simpleSplit(text, font, size, available)
        while len(lines) > max_lines or any(pdf.stringWidth(line, font, size) > available for line in lines):
            size -= 0.5
            lines = simpleSplit(text, font, size, available)
        pdf.setFont(font, size)
        draw = pdf.drawCentredString if centered else pdf.drawString
        for line in lines:
            draw(x, y, line)
            y -= size + 2
        return y

    for index, (station, agent) in enumerate(authorized):
        slot = index % 8
        if slot == 0:
            if index:
                pdf.showPage()
            pdf.setFont("Helvetica", 9)
            pdf.drawString(margin, height - 27, "Print on A4 at actual size and cut along the badge borders.")
            pdf.drawRightString(width - margin, height - 27, f"Page {index // 8 + 1} of {(len(authorized) + 7) // 8}")

        x = margin + (slot % 2) * (card_width + gap)
        top = height - 42 - (slot // 2) * (card_height + gap)
        bottom = top - card_height
        right = x + card_width
        pdf.setFillColor(colors.white)
        if odm:
            pdf.roundRect(x, bottom, card_width, card_height, 10, fill=1, stroke=0)
            pdf.saveState()
            outline = pdf.beginPath()
            outline.roundRect(x, bottom, card_width, card_height, 10)
            pdf.clipPath(outline, stroke=0, fill=0)

            for color, left, crest, dip, end in (
                (orange, 15, 3, 4, 17),
                (gold, 12, 5, 1, 14),
                (bright_blue, 7, 26, -7, 10),
                (blue, 4, 21, -9, 7),
            ):
                wave = pdf.beginPath()
                wave.moveTo(x, bottom + left)
                wave.curveTo(x + card_width * 0.35, bottom + crest,
                             x + card_width * 0.68, bottom + dip, right, bottom + end)
                wave.lineTo(right, bottom)
                wave.lineTo(x, bottom)
                wave.close()
                pdf.setFillColor(color)
                pdf.drawPath(wave, fill=1, stroke=0)
            pdf.restoreState()

            if logo:
                pdf.saveState()
                pdf.setFillAlpha(0.10)
                pdf.drawImage(logo, x + (card_width - 96) / 2, top - 151, 96, 96,
                              preserveAspectRatio=True, anchor="c")
                pdf.restoreState()
                pdf.drawImage(logo, x + 9, top - 36, 35, 33,
                              preserveAspectRatio=True, anchor="c")
            if necc_logo:
                pdf.drawImage(necc_logo, right - 63, top - 33, 53, 28,
                              preserveAspectRatio=True, anchor="c", mask="auto")
            pdf.setFillColor(blue)
            masthead_center = x + (52 + card_width - 63) / 2
            masthead_width = card_width - 121
            write("ORANGE DEMOCRATIC", masthead_center, top - 13, 12, bold=True,
                  available=masthead_width, centered=True)
            write("MOVEMENT", masthead_center, top - 24.5, 12, bold=True,
                  available=masthead_width, centered=True)
            pdf.setFillColor(colors.HexColor("#AD4C00"))
            write("Kenya’s Largest Political Party", masthead_center, top - 33.5, 8.5, bold=True,
                  available=masthead_width, centered=True)

            ribbon_left = x + 10
            ribbon_width = card_width - 20
            pdf.setFillColor(orange)
            pdf.rect(x, top - 51, card_width, 3, fill=1, stroke=0)
            pdf.setFillColor(blue)
            pdf.setStrokeColor(orange)
            pdf.setLineWidth(1.5)
            pdf.roundRect(ribbon_left, top - 57, ribbon_width, 21, 7, fill=1, stroke=1)
            pdf.setFillColor(colors.white)
            write("POLLING STATION AGENT", x + card_width / 2, top - 51, 15,
                  bold=True, available=ribbon_width - 16, centered=True)
        else:
            pdf.rect(x, bottom, card_width, card_height, fill=1, stroke=0)
            pdf.setFillColor(blue)
            pdf.rect(x, top - 36, card_width, 30, fill=1, stroke=0)
            pdf.setFillColor(colors.white)
            write(f"{party} | POLLING STATION AGENT", x + 10, top - 25, 11, bold=True)

        body_width = card_width - (88 if portrait else 24)
        if portrait:
            photo_x = x + card_width - 58
            photo_bottom = top - (124 if odm else 112)
            pdf.drawImage(portrait, photo_x, photo_bottom, 46, 58)
            pdf.setStrokeColor(orange if odm else blue)
            pdf.setLineWidth(1.3)
            pdf.rect(photo_x, photo_bottom, 46, 58, fill=0, stroke=1)
            pdf.setFillColor(blue)
            write(candidate_name, photo_x + 23, photo_bottom - 10, 8, bold=True,
                  max_lines=3, available=66, centered=True)
        pdf.setFillColor(orange if odm else blue)
        name_bottom = write(agent["full_name"], x + 12, top - (76 if odm else 60), 14, bold=True,
                            max_lines=2, available=body_width)
        pdf.setFillColor(blue)
        write(f"National ID: {agent['national_id']}", x + 12, name_bottom + 1, 9,
              available=body_width)
        write(station["name"], x + 12, top - (121 if odm else 110), 11, bold=True, max_lines=2, available=body_width)
        area = " / ".join(station["labels"][field] for field in ("ward", "constituency", "county"))
        area_offset = (148 if portrait else 143) if odm else 138
        write(area, x + 12, top - area_offset, 8.5, available=body_width)
        if not portrait:
            write(f"Aspirant: {candidate_name}", x + 12, top - (155 if odm else 152), 9)
        role = f"{contest.upper()} AGENT"
        write(role, x + 12, top - (167 if odm else 168), 14, bold=True,
              available=body_width if portrait else card_width - 24)
        pdf.setStrokeColor(orange if odm else blue)
        pdf.setLineWidth(1.5 if odm else 1)
        if odm:
            pdf.roundRect(x, bottom, card_width, card_height, 10, fill=0, stroke=1)
        else:
            pdf.rect(x, bottom, card_width, card_height, fill=0, stroke=1)
    pdf.save()
    return buffer.getvalue()


class AgentEmailError(RuntimeError):
    """A delivery failure with a message suitable for the aspirant."""


def email_pdf(recipient, pdf, *, badges=False):
    host = os.getenv("SMTP_HOST", "").strip()
    username = os.getenv("SMTP_USERNAME", "").strip()
    sender = os.getenv("SMTP_FROM_EMAIL", "").strip() or username
    if not host or not sender:
        raise AgentEmailError("Agent email is not configured. Ask an administrator to check the mail settings.")
    implicit_tls = os.getenv("SMTP_USE_SSL", "").strip().lower() in {"1","true","yes"}
    try:
        port = int(os.getenv("SMTP_PORT") or (465 if implicit_tls else 587))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError as exc:
        raise AgentEmailError("The mail server port is invalid. Ask an administrator to check the mail settings.") from exc
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    if badges:
        message["Subject"] = "Your printable polling station agent badges"
        message.set_content("Print the attached badges on A4 at actual size, then cut along the borders. Each badge is for the polling station printed on it.")
        filename = "Polling_Station_Agent_Badges.pdf"
    else:
        message["Subject"] = "Your aspirant agent coverage report"
        message.set_content("The attached report lists your authorized agents and polling stations that still need an authorized agent.")
        filename = "Aspirant_Agent_Coverage.pdf"
    message.add_attachment(pdf, maintype="application", subtype="pdf", filename=filename)
    context = ssl.create_default_context()
    try:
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
    except smtplib.SMTPAuthenticationError as exc:
        raise AgentEmailError("The mail server rejected the portal’s sign-in. Ask an administrator to check the mail credentials.") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise AgentEmailError("The mail server rejected your registered email address. Ask an administrator to check it.") from exc
    except smtplib.SMTPServerDisconnected as exc:
        raise AgentEmailError("The mail server disconnected before confirming delivery. Check your inbox before retrying.") from exc
    except smtplib.SMTPException as exc:
        raise AgentEmailError("The mail server could not accept this message. Ask an administrator to check the mail logs.") from exc
    except OSError as exc:
        raise AgentEmailError("The portal could not reach the mail server or confirm delivery. Check your inbox before retrying.") from exc
