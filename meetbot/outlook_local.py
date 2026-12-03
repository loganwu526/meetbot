"""Reads the calendar of the desktop (classic) Outlook that is running on this PC, through COM. Read-only.

Needs Windows, the pywin32 package and classic Outlook (not "new Outlook" or Outlook on the web) already open:
the Outlook that is running is used as it is, so no password or admin approval is involved.
"""

from dataclasses import dataclass
from datetime import datetime

OL_FOLDER_CALENDAR = 9
OL_MEETING_CANCELED = (5, 7)  # olMeetingCanceled, olMeetingReceivedAndCanceled
OL_RESPONSE_DECLINED = 4
MAX_ITEMS = 2000


class OutlookError(Exception):
    """Outlook cannot be read right now; the message says what to do."""


@dataclass
class Appointment:
    uid: str
    title: str
    start: datetime  # naive, local time
    end: datetime
    texts: list[str]  # places a meeting link may be (location, body)
    organizer_name: str = ""
    organizer_email: str = ""  # "" when Outlook cannot turn the organizer into a mail address


def _smtp_address(item, cache: dict) -> tuple[str, str]:
    """(organizer name, organizer SMTP address) of an appointment; the address is "" if it cannot be found.

    Exchange keeps people as internal addresses ("/O=...") that are no use to a mail server; GetExchangeUser()
    gives the real one. Looked up once per organizer name per read.
    """
    name = str(getattr(item, "Organizer", "") or "")
    if name in cache:
        return name, cache[name]
    address = ""
    try:
        entry = item.GetOrganizer()
        if entry is not None:
            user = entry.GetExchangeUser() if entry.AddressEntryUserType in (0, 5) else None
            if user is not None and user.PrimarySmtpAddress:
                address = str(user.PrimarySmtpAddress)
            elif "@" in str(entry.Address or "") and not str(entry.Address).upper().startswith("/O="):
                address = str(entry.Address)
    except Exception:
        address = ""
    cache[name] = address
    return name, address


def _wall_clock(value) -> datetime:
    # Outlook hands over local time but pywin32 labels it with an unrelated time zone (e.g. "UTC+00:00 Dublin"),
    # so only the clock fields are trusted; the label would shift every meeting by hours.
    return datetime(value.year, value.month, value.day, value.hour, value.minute, value.second)


def read_appointments(start: datetime, end: datetime) -> list[Appointment]:
    """Appointments overlapping [start, end] (naive local times), recurring ones expanded.

    All-day, cancelled and declined items are left out. Runs a blocking COM call: call it from a worker thread.
    """
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        raise OutlookError("這台電腦不能直接讀 Outlook（需要 Windows 和 pywin32 套件）")

    pythoncom.CoInitialize()  # COM must be set up in every thread that uses it
    try:
        try:
            app = win32com.client.GetActiveObject("Outlook.Application")
        except Exception:
            # GetActiveObject only attaches to a running Outlook; Dispatch would start one in the background.
            raise OutlookError("找不到執行中的桌面版 Outlook。請先打開 Outlook（要是桌面版，不是新版 Outlook 或網頁版）")
        try:
            items = app.GetNamespace("MAPI").GetDefaultFolder(OL_FOLDER_CALENDAR).Items
            items.IncludeRecurrences = True
            items.Sort("[Start]")
            fmt = "%m/%d/%Y %H:%M"  # 24-hour clock: no AM/PM text that depends on the Windows language
            window = items.Restrict(f"[Start] <= '{end.strftime(fmt)}' AND [End] >= '{start.strftime(fmt)}'")
        except Exception as e:
            raise OutlookError(f"無法讀取 Outlook 行事曆：{e}")

        found = []
        organizers: dict[str, str] = {}
        for item in window:
            if len(found) >= MAX_ITEMS:
                break
            try:
                if item.AllDayEvent or item.MeetingStatus in OL_MEETING_CANCELED or item.ResponseStatus == OL_RESPONSE_DECLINED:
                    continue
                org_name, org_email = _smtp_address(item, organizers)
                found.append(Appointment(
                    uid=str(item.GlobalAppointmentID or item.EntryID),
                    title=str(item.Subject or ""),
                    start=_wall_clock(item.Start),
                    end=_wall_clock(item.End),
                    texts=[str(item.Location or ""), str(item.Body or "")[:50000]],
                    organizer_name=org_name, organizer_email=org_email,
                ))
            except Exception:
                continue  # one unreadable item must not hide the rest
        return found
    finally:
        pythoncom.CoUninitialize()
