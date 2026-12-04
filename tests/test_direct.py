"""Direct mode of the desktop recorder: a recording goes straight to the transcription site, its progress is followed and
the result is mailed. The site is a stand-in web server; the mail server is a stand-in that writes down what it was
asked to send. What these tests cannot say: how the real site and the real mail relay behave."""

import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta

import imageio_ffmpeg
import pytest
import uvicorn
from fastapi import FastAPI, File, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from meetbot.desktop import direct
from meetbot.mailer import MailError, Mailer

NOW = datetime(2026, 12, 4, 10, 0, 0)


def make_docx() -> bytes:
    """A small but real Word file (a zip with the parts Word needs), with bytes that are not valid text."""
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/document.xml", '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   '<w:body><w:p><w:r><w:t>會議摘要</w:t></w:r></w:p></w:body></w:document>')
        z.writestr("blob.bin", bytes(range(256)) * 8)
    return buf.getvalue()


DOCX = make_docx()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Site:
    """A fake transcription site."""

    def __init__(self):
        self.jobs: dict[str, dict] = {}
        self.reject = False
        self.summary = "摘要：下週完成報價。"
        self.uploaded: list[str] = []
        self.app = FastAPI()
        site = self

        @self.app.post("/api/jobs")
        async def create(file: UploadFile = File(...)):
            await file.read()
            if site.reject:
                return JSONResponse({"detail": "不支援的格式"}, status_code=400)
            site.uploaded.append(file.filename)
            jid = f"job-{len(site.uploaded)}"
            site.jobs[jid] = {"id": jid, "status": "pending", "stage": None, "progress_pct": None, "error_message": None,
                              "result_docx": None, "result_txt": None}
            return {"job_id": jid, "status": "pending"}

        @self.app.get("/api/jobs/{jid}")
        async def get(jid: str):
            if jid not in site.jobs:
                return JSONResponse({"detail": "not found"}, status_code=404)
            return site.jobs[jid]

        @self.app.get("/api/jobs/{jid}/download/{name}")
        async def download(jid: str, name: str):
            return PlainTextResponse(site.summary) if name.endswith(".txt") else Response(DOCX, media_type="application/octet-stream")

        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="error"))
        threading.Thread(target=self.server.run, daemon=True).start()
        for _ in range(100):
            if self.server.started:
                break
            time.sleep(0.05)
        self.base = f"http://127.0.0.1:{self.port}"

    def finish(self, jid, summary_name="摘要.txt"):
        self.jobs[jid].update(status="done", stage="done", result_docx="摘要.docx", result_txt=summary_name)

    def stop(self):
        self.server.should_exit = True


@pytest.fixture
def site():
    s = Site()
    yield s
    s.stop()


class FakeMailer:
    enabled = True
    problem = ""

    def __init__(self):
        self.sent, self.fail_times, self.fail_permanent = [], 0, False

    async def send(self, to, subject, body, attachments):
        if self.fail_times:
            self.fail_times -= 1
            raise MailError("連不上郵件伺服器", permanent=self.fail_permanent)
        self.sent.append({"to": to, "subject": subject, "body": body, "attachments": [a[0] for a in attachments],
                          "data": {a[0]: a[1] for a in attachments}, "mime": {a[0]: a[2] for a in attachments}})


@pytest.fixture
def mailer(monkeypatch):
    m = FakeMailer()
    monkeypatch.setattr(direct, "make_mailer", lambda defaults: m)
    monkeypatch.setattr(direct, "load_defaults", lambda: {"mail_subject_prefix": "[會議摘要] "})
    return m


@pytest.fixture
def mp3(tmp_path):
    path = tmp_path / "20261204_1000_週會.mp3"
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=3", "-c:a", "libmp3lame", str(path)], check=True)
    return path


def levels(messages):
    return [lvl for lvl, _ in messages]


# ---- addresses and settings -----------------------------------------------------------------------------------

def test_the_site_address_is_tidied():
    assert direct.normalize_base("192.168.1.5:18030") == "http://192.168.1.5:18030"
    assert direct.normalize_base(" http://host:1/ ") == "http://host:1"
    assert direct.normalize_base("http://host:1/api/jobs") == "http://host:1"
    assert direct.normalize_base("") == ""


def test_recipients_me_and_optionally_the_organizer_inside_the_allowed_domains():
    d = {"mail_allowed_domains": "example.test"}
    assert direct.choose_recipients("me@example.test", "boss@example.test", False, d) == (["me@example.test"], [])
    assert direct.choose_recipients("me@example.test", "boss@example.test", True, d) == (["me@example.test", "boss@example.test"], [])
    assert direct.choose_recipients("me@example.test", "x@elsewhere.org", True, d) == (["me@example.test"], ["x@elsewhere.org"])
    assert direct.choose_recipients("", "", False, d) == ([], [])
    assert direct.choose_recipients("me@anywhere.org", "", False, {}) == (["me@anywhere.org"], []), "no list = no limit"
    with pytest.raises(ValueError):
        direct.choose_recipients("not an address", "", False, d)


def test_defaults_file_is_found_and_a_damaged_one_ignored(tmp_path, monkeypatch):
    good, bad = tmp_path / "a.json", tmp_path / "b.json"
    bad.write_text("{oops", encoding="utf-8")
    good.write_text('{"transcribe_url": "http://x:1", "smtp_host": "relay"}', encoding="utf-8-sig")
    monkeypatch.setattr(direct, "defaults_paths", lambda: [tmp_path / "missing.json", bad, good])
    assert direct.load_defaults()["transcribe_url"] == "http://x:1"
    monkeypatch.setattr(direct, "defaults_paths", lambda: [bad])
    assert direct.load_defaults() == {}
    mailer = direct.make_mailer({"smtp_host": "relay", "mail_from": "bot@example.test"})
    assert mailer.enabled and not direct.make_mailer({}).enabled


# ---- the whole way ------------------------------------------------------------------------------------------------

def test_upload_follow_and_mail(site, mailer, mp3):
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW + timedelta(hours=1), site.base, ["me@example.test"], now=NOW)
    assert direct.active(jobs)

    msgs = direct.step(jobs, NOW)
    assert jobs[0]["status"] == "sent" and jobs[0]["remote_id"] == "job-1"
    assert site.uploaded == ["20261204_1000_週會.m4a"], "sent as the cleaned m4a copy, named after the recording"
    assert not (mp3.parent / "20261204_1000_週會.upload.m4a").exists(), "the temporary copy is removed"
    assert mp3.exists(), "the recording itself stays"
    assert levels(msgs) == ["info"]

    site.jobs["job-1"].update(status="processing", stage="transcribing", progress_pct=42.0)
    msgs = direct.step(jobs, NOW + timedelta(seconds=10))
    assert jobs[0]["pct"] == 42.0 and any("42%" in t for _, t in msgs)
    assert direct.step(jobs, NOW + timedelta(seconds=20)) == [], "no news, no message"

    site.finish("job-1")
    msgs = direct.step(jobs, NOW + timedelta(seconds=30))
    assert jobs[0]["status"] == "done" and ("good", "轉錄完成：週會") in msgs
    assert [f["name"] for f in jobs[0]["files"]] == ["摘要.docx", "摘要.txt"]
    assert mailer.sent == [], "mailing is its own step"

    msgs = direct.step(jobs, NOW + timedelta(seconds=40))
    assert len(mailer.sent) == 1
    mail = mailer.sent[0]
    assert mail["to"] == ["me@example.test"] and mail["subject"] == "[會議摘要] 週會"
    assert "下週完成報價" in mail["body"] and sorted(mail["attachments"]) == ["摘要.docx", "摘要.txt"]
    assert mail["data"]["摘要.docx"] == DOCX, "the Word file arrives byte for byte"
    assert mail["mime"]["摘要.docx"].endswith("wordprocessingml.document")
    assert mail["data"]["摘要.txt"].decode("utf-8") == "摘要：下週完成報價。"
    assert jobs[0]["mail"]["status"] == "sent" and levels(msgs) == ["good"]
    assert not direct.active(jobs)
    assert direct.step(jobs, NOW + timedelta(minutes=5)) == [] and len(mailer.sent) == 1, "mailed once only"


def test_without_a_recipient_nothing_is_mailed(site, mailer, mp3):
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, site.base, [], now=NOW)
    direct.step(jobs, NOW)
    site.finish("job-1")
    direct.step(jobs, NOW + timedelta(seconds=10))
    assert jobs[0]["status"] == "done" and jobs[0]["mail"]["status"] == "none" and mailer.sent == []
    assert not direct.active(jobs)


def test_an_empty_transcript_is_not_mailed(site, mailer, mp3):
    site.summary = "本次會議無法產出有效的會議摘要"
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, site.base, ["me@example.test"], now=NOW)
    direct.step(jobs, NOW)
    site.finish("job-1")
    direct.step(jobs, NOW + timedelta(seconds=10))
    msgs = direct.step(jobs, NOW + timedelta(seconds=20))
    assert jobs[0]["mail"]["status"] == "held" and mailer.sent == [] and levels(msgs) == ["bad"]


def test_mail_trouble_is_retried_and_then_given_up(site, mailer, mp3):
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, site.base, ["me@example.test"], now=NOW)
    direct.step(jobs, NOW)
    site.finish("job-1")
    t = NOW + timedelta(seconds=10)
    direct.step(jobs, t)
    mailer.fail_times = 1
    msgs = direct.step(jobs, t)
    assert jobs[0]["mail"]["status"] == "pending" and levels(msgs) == ["info"] and mailer.sent == []
    assert direct.step(jobs, t + timedelta(seconds=5)) == [], "waits for the retry time"
    direct.step(jobs, t + timedelta(seconds=31))
    assert len(mailer.sent) == 1 and jobs[0]["mail"]["status"] == "sent"

    jobs2 = []
    direct.add_job(jobs2, mp3, "第二場", NOW, NOW, site.base, ["me@example.test"], now=NOW)
    direct.step(jobs2, NOW)
    site.finish("job-2")
    direct.step(jobs2, t)
    mailer.fail_times, mailer.fail_permanent = 99, True
    msgs = direct.step(jobs2, t)
    assert jobs2[0]["mail"]["status"] == "failed" and levels(msgs) == ["bad"], "a refusal is final: no retries"


def test_no_mail_server_configured_says_so(site, mp3, monkeypatch):
    monkeypatch.setattr(direct, "load_defaults", lambda: {})
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, site.base, ["me@example.test"], now=NOW)
    direct.step(jobs, NOW)
    site.finish("job-1")
    direct.step(jobs, NOW + timedelta(seconds=10))
    msgs = direct.step(jobs, NOW + timedelta(seconds=20))
    assert jobs[0]["mail"]["status"] == "off" and levels(msgs) == ["bad"] and "郵件伺服器" in msgs[0][1]


# ---- things going wrong ---------------------------------------------------------------------------------------------

def test_the_site_refusing_the_file_is_final(site, mailer, mp3):
    site.reject = True
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, site.base, ["me@example.test"], now=NOW)
    msgs = direct.step(jobs, NOW)
    assert jobs[0]["status"] == "failed" and "不支援" in jobs[0]["error"] and levels(msgs) == ["bad"]
    assert direct.step(jobs, NOW + timedelta(hours=1)) == [], "no retry for a refusal"


def test_a_site_that_is_down_is_retried_with_growing_waits_then_given_up(mailer, mp3):
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, f"http://127.0.0.1:{free_port()}", [], now=NOW)
    t, seen = NOW, []
    for n in range(len(direct.UPLOAD_DELAYS)):
        msgs = direct.step(jobs, t)
        assert jobs[0]["status"] == "pending" and levels(msgs) == ["info"], n
        wait = datetime.fromisoformat(jobs[0]["next_try"]) - t
        seen.append(int(wait.total_seconds()))
        assert direct.step(jobs, t + wait - timedelta(seconds=1)) == [], "not before the wait is over"
        t += wait
    assert seen == direct.UPLOAD_DELAYS
    msgs = direct.step(jobs, t)
    assert jobs[0]["status"] == "failed" and levels(msgs) == ["bad"] and str(mp3) in msgs[0][1], "tells where the file is"


def test_the_site_comes_back_after_a_while(site, mailer, mp3):
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, "http://127.0.0.1:1", [], now=NOW)
    direct.step(jobs, NOW)
    assert jobs[0]["status"] == "pending" and jobs[0]["attempts"] == 1
    jobs[0]["base"] = site.base  # (the address is fixed in the settings)
    direct.step(jobs, NOW + timedelta(seconds=31))
    assert jobs[0]["status"] == "sent" and jobs[0]["attempts"] == 1


def test_a_deleted_recording_is_reported(site, mailer, tmp_path):
    jobs = []
    direct.add_job(jobs, tmp_path / "gone.mp3", "週會", NOW, NOW, site.base, [], now=NOW)
    msgs = direct.step(jobs, NOW)
    assert jobs[0]["status"] == "failed" and "錄音檔" in msgs[0][1]


def test_the_site_forgetting_the_job_or_failing_it(site, mailer, mp3):
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, site.base, [], now=NOW)
    direct.step(jobs, NOW)
    site.jobs["job-1"].update(status="error", error_message="音檔損壞，無法轉錄")
    msgs = direct.step(jobs, NOW + timedelta(seconds=10))
    assert jobs[0]["status"] == "failed" and "音檔損壞" in jobs[0]["error"] and levels(msgs) == ["bad"]

    direct.add_job(jobs, mp3, "第二場", NOW, NOW, site.base, [], now=NOW)
    direct.step(jobs, NOW)
    del site.jobs["job-2"]
    msgs = direct.step(jobs, NOW + timedelta(seconds=20))
    assert jobs[1]["status"] == "failed" and "找不到" in jobs[1]["error"]


def test_network_trouble_while_following_just_waits(site, mailer, mp3):
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, site.base, [], now=NOW)
    direct.step(jobs, NOW)
    jobs[0]["base"] = "http://127.0.0.1:1"
    assert direct.step(jobs, NOW + timedelta(minutes=1)) == [] and jobs[0]["status"] == "sent"
    msgs = direct.step(jobs, NOW + timedelta(days=8))
    assert jobs[0]["status"] == "failed" and levels(msgs) == ["bad"], "gives up after a week"


def test_finished_jobs_are_dropped_after_a_few_days(site, mailer, mp3):
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, site.base, [], now=NOW)
    direct.step(jobs, NOW)
    site.finish("job-1")
    direct.step(jobs, NOW + timedelta(seconds=10))
    direct.step(jobs, NOW + timedelta(seconds=20))
    assert len(jobs) == 1, "kept for a while"
    direct.step(jobs, NOW + timedelta(days=4))
    assert jobs == []


def test_jobs_survive_a_restart_as_plain_json(site, mailer, mp3):
    import json
    jobs = []
    direct.add_job(jobs, mp3, "週會", NOW, NOW, site.base, ["me@example.test"], now=NOW)
    direct.step(jobs, NOW)
    restored = json.loads(json.dumps(jobs))
    site.finish("job-1")
    direct.step(restored, NOW + timedelta(seconds=10))
    direct.step(restored, NOW + timedelta(seconds=20))
    assert restored[0]["mail"]["status"] == "sent" and len(mailer.sent) == 1


# ---- the window ---------------------------------------------------------------------------------------------------

def test_the_window_shows_the_fields_and_fills_the_site_address_from_the_defaults(monkeypatch, tmp_path):
    tk = pytest.importorskip("tkinter")
    import meetbot.desktop.app as appmod
    monkeypatch.setenv("MEETBOT_APP_DIR", str(tmp_path))
    monkeypatch.setattr(direct, "load_defaults", lambda: {"transcribe_url": "http://site.test:18030"})
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no screen available")
    root.withdraw()
    try:
        monkeypatch.setattr(appmod, "list_devices", lambda: ([], [], None, None))
        app = appmod.App(root, settings_path=tmp_path / "d.json")
        assert app.tx_var.get() == "http://site.test:18030"
        app.mail_var.set("me@example.test")
        app.mail_org_var.set(True)
        app.save_settings()
        saved = appmod.Settings.load(tmp_path / "d.json")
        assert saved.transcribe_url == "http://site.test:18030" and saved.my_email == "me@example.test" and saved.mail_organizer
        assert saved.direct_jobs == []
    finally:
        root.destroy()


def test_the_real_mail_carries_the_word_file_unchanged():
    """The message the mail server would receive: parsed back, the attachment is the same file."""
    from email import message_from_bytes, policy
    mailer = direct.make_mailer({"smtp_host": "relay.example.test", "mail_from": "bot@example.test"})
    msg = mailer.build(["me@example.test"], "[會議摘要] 週會", "內文", [("摘要.docx", DOCX, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                                                                    ("摘要.txt", "摘要".encode("utf-8"), "text/plain")])
    received = message_from_bytes(msg.as_bytes(), policy=policy.default)
    parts = {p.get_filename(): p for p in received.iter_attachments()}
    assert sorted(parts) == ["摘要.docx", "摘要.txt"]
    assert parts["摘要.docx"].get_content() == DOCX
    assert parts["摘要.docx"].get_content_type() == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert isinstance(mailer, Mailer)
