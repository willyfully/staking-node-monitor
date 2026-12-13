"""Notification channels: email (SMTP) and Discord webhook."""

import logging
import smtplib
import socket
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests

log = logging.getLogger("node_monitor")

ICONS = {"critical": "🔴", "warning": "🟠", "info": "🔵", "resolved": "✅", "report": "📊"}
DISCORD_COLORS = {"critical": 0xD93025, "warning": 0xF29900, "info": 0x1A73E8,
                  "resolved": 0x188038, "report": 0x5F6368}
DISCORD_LIMIT = 1900


class Notifier:
    def __init__(self, cfg):
        self.email = cfg.email
        self.discord = cfg.discord
        self.host = socket.gethostname()

    def send(self, level, title, text, html=None, is_report=False):
        """level: critical | warning | info | resolved | report."""
        log.info("Notify [%s] %s\n%s", level, title, text)
        # "resolved" messages go wherever the alert they close could have gone.
        lvl = "warning" if level == "resolved" else level
        subject = f"{ICONS.get(level, '')} {title}".strip()
        if self.email.enabled and (self.email.daily_report if is_report else lvl in self.email.levels):
            self._email(subject, text, html)
        if self.discord.enabled and (self.discord.daily_report if is_report else lvl in self.discord.levels):
            self._discord(level, subject, text)

    def _email(self, subject, text, html):
        try:
            msg = MIMEMultipart("alternative")
            msg["From"] = self.email.sender
            msg["To"] = ", ".join(self.email.recipients)
            msg["Subject"] = f"[{self.host}] {subject}"
            msg.attach(MIMEText(text, "plain", "utf-8"))
            if html:
                msg.attach(MIMEText(html, "html", "utf-8"))
            if self.email.security == "ssl":
                smtp = smtplib.SMTP_SSL(self.email.smtp_server, self.email.smtp_port, timeout=30)
            else:
                smtp = smtplib.SMTP(self.email.smtp_server, self.email.smtp_port, timeout=30)
            with smtp as s:
                if self.email.security == "starttls":
                    s.starttls()
                if self.email.username:
                    s.login(self.email.username, self.email.password)
                s.send_message(msg)
        except Exception as e:  # never let a notification failure stop monitoring
            hint = ""
            if isinstance(e, smtplib.SMTPServerDisconnected) and self.email.security != "ssl":
                hint = " (port 465 needs security = ssl)"
            elif isinstance(e, smtplib.SMTPAuthenticationError):
                hint = " (check username/password; Gmail and others need an app password)"
            log.error("Email failed: %s: %s%s", type(e).__name__, e, hint)

    def _discord(self, level, subject, text):
        mention = self.discord.critical_mention if level == "critical" else ""
        chunks = _split(text, DISCORD_LIMIT)
        for i, chunk in enumerate(chunks):
            payload = {
                "content": mention if (i == 0 and mention) else None,
                "embeds": [{
                    "title": subject if i == 0 else f"{subject} ({i + 1}/{len(chunks)})",
                    "description": f"```\n{chunk}\n```",
                    "color": DISCORD_COLORS.get(level, 0),
                    "footer": {"text": self.host},
                }],
            }
            try:
                r = requests.post(self.discord.webhook_url, json=payload, timeout=15)
                if r.status_code >= 300:
                    log.error("Discord failed: HTTP %s %s", r.status_code, r.text[:200])
            except requests.RequestException as e:
                log.error("Discord failed: %s", e)


def _split(text, limit):
    """Split on line boundaries into chunks shorter than limit."""
    chunks, cur = [], ""
    for line in text.splitlines():
        if len(cur) + len(line) + 1 > limit and cur:
            chunks.append(cur)
            cur = ""
        cur += line[:limit] + "\n"
    if cur:
        chunks.append(cur)
    return [c.rstrip("\n") for c in chunks] or [""]
