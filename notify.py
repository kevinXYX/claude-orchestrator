"""Windows toast notifications for the dashboard. No-op on anything but Windows."""
import base64
import os
import re
import subprocess
from xml.sax.saxutils import escape, quoteattr

APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
# PowerShell 5.1's LoadXml rejects these, and some (the curly quotes U+2018/2019/201A/201B) are
# single-quote delimiters to the shell: never embed task text as a quoted literal, only as base64.
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def ps_quote(s):
    return "'" + s.replace("'", "''") + "'"


def toast(title, body, url=None):
    """Show a toast without blocking. Returns True once a process was started, False on any failure."""
    if os.name != "nt" or os.environ.get("CCO_NOTIFY") == "off":
        return False
    try:
        title = escape(CONTROL_CHARS.sub("", title or "")[:80])
        body = escape(CONTROL_CHARS.sub("", body or "")[:200])
        attrs = f" activationType=\"protocol\" launch={quoteattr(url)}" if url else ""
        xml = (f"<toast{attrs}><visual><binding template=\"ToastGeneric\">"
               f"<text>{title}</text><text>{body}</text></binding></visual></toast>")
        # The XML (title/body/url, all untrusted) travels only as base64, never as a quoted PowerShell
        # string literal, so no task text can close a quote and inject a command.
        xml_b64 = base64.b64encode(xml.encode("utf-8")).decode("ascii")
        script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null\n"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType = WindowsRuntime] > $null\n"
            "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
            f"$xml.LoadXml([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{xml_b64}')))\n"
            "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml\n"
            f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier({ps_quote(APP_ID)}).Show($toast)\n"
        )
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                         creationflags=subprocess.CREATE_NO_WINDOW, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False
