# email_sender.py
#
# Sends the finished composition by email. SMTP credentials live in
# email_config.py, not here or in theme.py, so real secrets stay in one
# easy-to-gitignore place.
#
# The kiosk sits on a flaky Wi-Fi (a chain of extenders in an old
# building), so sending is built to survive network hiccups:
#   1. send_image() retries transient network errors (DNS failure
#      "Errno 3", "Errno 104 connection reset", timeouts, 4xx replies) a
#      few times within a short time budget, while the visitor waits.
#   2. If it still fails, the caller can hand the picture to the outbox
#      (queue_for_later()) -- a folder on disk that a background thread
#      (start_outbox_worker()) keeps retrying every minute, across reboots.
# Permanent errors (wrong login, recipient address rejected) are NOT
# retried or queued -- the visitor sees them and can fix the address.

import io
import json
import logging
import os
import shutil
import smtplib
import threading
import time
import uuid
from email.message import EmailMessage

import email_config

# Child of Kivy's logger, so these lines land in ~/.kivy/logs and the
# systemd journal next to the rest of the app's output.
log = logging.getLogger("kivy.galanda_email")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTBOX_DIR = os.path.join(BASE_DIR, "outbox")
OUTBOX_FAILED_DIR = os.path.join(OUTBOX_DIR, "failed")

SMTP_TIMEOUT = 15          # seconds per network operation
ATTEMPTS = 3               # tries per send_image() call
RETRY_DELAYS = (2, 4)      # pause before 2nd / 3rd attempt
TIME_BUDGET = 25           # don't start a new attempt after this many seconds
OUTBOX_INTERVAL = 60       # seconds between outbox retry rounds
OUTBOX_MAX_AGE = 3 * 24 * 3600  # give up on queued mails older than this


class EmailSendError(Exception):
    """Raised when the picture couldn't be emailed -- missing SMTP
    configuration, or a network/auth failure. Callers should catch this and
    show the user a friendly message instead of crashing the kiosk.

    `transient` is True for network-type failures worth retrying later
    (the picture can go to the outbox); False for permanent ones."""

    def __init__(self, message, transient=False):
        super().__init__(message)
        self.transient = transient


def _is_transient(error):
    if isinstance(error, (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused,
                          smtplib.SMTPSenderRefused)):
        return False
    if isinstance(error, smtplib.SMTPResponseException):
        return 400 <= error.smtp_code < 500
    # SMTPServerDisconnected, SMTPConnectError, socket.gaierror (Errno 3),
    # ConnectionResetError (Errno 104), TimeoutError ... are all OSError /
    # SMTPException subclasses that a later retry can fix.
    return isinstance(error, (smtplib.SMTPException, OSError))


def _attachment(image_path):
    """JPEG (much smaller upload than PNG -- fewer chances for the flaky
    link to drop mid-send); falls back to the original PNG if Pillow can't
    convert it."""
    try:
        from PIL import Image

        with Image.open(image_path) as image:
            if image.mode in ("RGBA", "LA", "P"):
                image = image.convert("RGBA")
                flat = Image.new("RGB", image.size, (255, 255, 255))
                flat.paste(image, mask=image.getchannel("A"))
                image = flat
            else:
                image = image.convert("RGB")
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=92, optimize=True)
            return buffer.getvalue(), "jpeg", "galanda.jpg"
    except Exception:  # noqa: BLE001 -- any Pillow problem: just send the PNG
        log.exception("Email: JPEG conversion failed, sending PNG")
        with open(image_path, "rb") as image_file:
            return image_file.read(), "png", "galanda.png"


def _build_message(to_address, image_path):
    message = EmailMessage()
    message["Subject"] = email_config.EMAIL_SUBJECT
    message["From"] = email_config.FROM_ADDRESS or email_config.SMTP_USERNAME
    message["To"] = to_address
    message.set_content(email_config.EMAIL_BODY)
    data, subtype, filename = _attachment(image_path)
    message.add_attachment(data, maintype="image", subtype=subtype, filename=filename)
    return message


def _send_once(message):
    with smtplib.SMTP(email_config.SMTP_HOST, email_config.SMTP_PORT, timeout=SMTP_TIMEOUT) as smtp:
        smtp.starttls()
        smtp.login(email_config.SMTP_USERNAME, email_config.SMTP_PASSWORD)
        smtp.send_message(message)


def send_image(to_address, image_path, attempts=ATTEMPTS):
    if not email_config.SMTP_HOST or not email_config.SMTP_USERNAME or not email_config.SMTP_PASSWORD:
        raise EmailSendError(
            "Email isn't configured yet -- fill in SMTP_HOST / SMTP_USERNAME / "
            "SMTP_PASSWORD in email_config.py."
        )

    message = _build_message(to_address, image_path)
    started = time.monotonic()
    last_error = None
    for attempt in range(attempts):
        if attempt:
            delay = RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)]
            if time.monotonic() - started + delay > TIME_BUDGET:
                break
            time.sleep(delay)
        try:
            _send_once(message)
            if attempt:
                log.info("Email: sent on attempt %d", attempt + 1)
            return
        except (smtplib.SMTPException, OSError) as error:
            last_error = error
            log.warning("Email: attempt %d failed: %r", attempt + 1, error)
            if not _is_transient(error):
                break

    raise EmailSendError(f"Couldn't send the email: {last_error}",
                         transient=_is_transient(last_error)) from last_error


# -- outbox -------------------------------------------------------------------

def queue_for_later(to_address, image_path):
    """Moves the exported picture into the outbox for the background worker
    to send once the network is back. Takes ownership of image_path."""
    os.makedirs(OUTBOX_DIR, exist_ok=True)
    item_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    shutil.move(image_path, os.path.join(OUTBOX_DIR, item_id + ".png"))
    # .json is written last (via an atomic rename) -- the worker only picks
    # up items whose .json exists, so it never sees a half-written item.
    tmp_path = os.path.join(OUTBOX_DIR, item_id + ".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as meta_file:
        json.dump({"to": to_address, "created": time.time()}, meta_file)
    os.replace(tmp_path, os.path.join(OUTBOX_DIR, item_id + ".json"))
    log.info("Email: queued to outbox: %s", item_id)


def _process_outbox():
    if not os.path.isdir(OUTBOX_DIR):
        return
    for name in sorted(os.listdir(OUTBOX_DIR)):
        if not name.endswith(".json"):
            continue
        meta_path = os.path.join(OUTBOX_DIR, name)
        image_path = meta_path[:-len(".json")] + ".png"
        try:
            with open(meta_path, encoding="utf-8") as meta_file:
                meta = json.load(meta_file)
            if not os.path.exists(image_path):
                os.remove(meta_path)
                continue
            if time.time() - meta.get("created", 0) > OUTBOX_MAX_AGE:
                raise EmailSendError("too old, giving up", transient=False)
            send_image(meta["to"], image_path, attempts=2)
        except EmailSendError as error:
            if error.transient:
                log.info("Email: Outbox: still offline (%s), will retry", error)
                return  # network still down -- don't hammer the rest now
            log.error("Email: Outbox: giving up on %s: %s", name, error)
            os.makedirs(OUTBOX_FAILED_DIR, exist_ok=True)
            for path in (meta_path, image_path):
                if os.path.exists(path):
                    shutil.move(path, os.path.join(OUTBOX_FAILED_DIR, os.path.basename(path)))
            continue
        except Exception:  # noqa: BLE001 -- never let the worker thread die
            log.exception("Email: Outbox: unexpected error on %s", name)
            continue
        os.remove(meta_path)
        os.remove(image_path)
        log.info("Email: Outbox: sent %s", name)


def start_outbox_worker():
    """Starts the daemon thread that keeps retrying queued emails."""
    def _loop():
        while True:
            try:
                _process_outbox()
            except Exception:  # noqa: BLE001
                log.exception("Email: Outbox worker error")
            time.sleep(OUTBOX_INTERVAL)

    threading.Thread(target=_loop, name="galanda-outbox", daemon=True).start()
