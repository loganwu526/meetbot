"""Mails the transcription result (summary in the body, files attached) over SMTP."""

from __future__ import annotations

import asyncio
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from typing import TYPE_CHECKING

from .addresses import MAX_RECIPIENTS, parse_addresses  # noqa: F401  (re-exported)

if TYPE_CHECKING:  # the desktop program has no pydantic: this module must not import the server settings at run time
    from .config import Settings


class MailError(RuntimeError):
    """Sending failed. `permanent` means trying again would not help (bad address, refused login...)."""

    def __init__(self, message: str, permanent: bool = False):
        super().__init__(message)
        self.permanent = permanent


class Mailer:
    def __init__(self, settings: Settings):
        self.s = settings
        self.sender = settings.mail_from.strip() or (settings.smtp_user if "@" in settings.smtp_user else "")

    @property
    def enabled(self) -> bool:
        return bool(self.s.smtp_host.strip() and self.sender)

    @property
    def problem(self) -> str:
        if not self.s.smtp_host.strip():
            return "尚未設定 SMTP 伺服器（MEETBOT_SMTP_HOST）"
        if not self.sender:
            return "尚未設定寄件人（MEETBOT_MAIL_FROM）"
        return ""

    def build(self, to: list[str], subject: str, body: str, attachments: list[tuple[str, bytes, str]]) -> EmailMessage:
        msg = EmailMessage()
        msg["From"] = formataddr((self.s.mail_from_name, parseaddr(self.sender)[1])) if self.s.mail_from_name else self.sender
        msg["To"] = ", ".join(to)
        msg["Subject"] = subject
        msg.set_content(body)
        for name, data, mime in attachments:
            maintype, _, subtype = mime.partition("/")
            msg.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream", filename=name)
        return msg

    async def send(self, to: list[str], subject: str, body: str, attachments: list[tuple[str, bytes, str]]) -> None:
        if not self.enabled:
            raise MailError(self.problem, permanent=True)
        msg = self.build(to, subject, body, attachments)
        await asyncio.to_thread(self._send_blocking, msg, to)

    def _send_blocking(self, msg: EmailMessage, to: list[str]) -> None:
        s = self.s
        try:
            if s.smtp_security == "ssl":
                server = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=30, context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30)
            with server:
                server.ehlo()
                if s.smtp_security == "starttls":
                    server.starttls(context=ssl.create_default_context())
                    server.ehlo()
                if s.smtp_user:
                    server.login(s.smtp_user, s.smtp_password)
                server.send_message(msg, from_addr=parseaddr(self.sender)[1], to_addrs=to)
        except smtplib.SMTPAuthenticationError as e:
            raise MailError(f"SMTP 登入失敗，請檢查帳號密碼：{e.smtp_error.decode(errors='replace')[:120]}", permanent=True)
        except smtplib.SMTPRecipientsRefused as e:
            # 4xx = "try again later" (greylisting, mailbox busy); only 5xx is a final no
            permanent = all(code >= 500 for code, _ in e.recipients.values())
            raise MailError(f"郵件伺服器拒絕收件者：{', '.join(e.recipients)}", permanent=permanent)
        except smtplib.SMTPSenderRefused as e:
            raise MailError(f"郵件伺服器拒絕寄件人 {self.sender}（{e.smtp_code}）：{e.smtp_error.decode(errors='replace')[:120]}",
                            permanent=e.smtp_code >= 500)
        except smtplib.SMTPResponseException as e:
            raise MailError(f"郵件伺服器回應 {e.smtp_code}：{e.smtp_error.decode(errors='replace')[:150]}", permanent=500 <= e.smtp_code < 600)
        except (smtplib.SMTPException, OSError) as e:
            raise MailError(f"連不上郵件伺服器 {s.smtp_host}:{s.smtp_port}：{e}")
