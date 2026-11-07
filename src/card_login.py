"""SBI Card (sbicard.com) web login, for the credit card.

SBI Card is SBI Cards and Payment Services, a different company from the
bank: the YONO session does not reach it, the card has its own user id and
password, and its own OTP. So this is a second login in the same fetch, not
another page of the savings one.

The site offers three ways in (Mobile No. / User ID / Card Details). This
uses User ID, because it is the only one that needs no card number and no
date of birth in .env. Its steps, in the site's own order:

  1. "User ID" tab          #selectUserSection
  2. user id + CAPTCHA      #user_id, #captcha_input, image #user-captcha-show-img
     then "Proceed"         #loginProceedBtnUser  -> /user/validate-user-id
  3. the authentication image is shown; tick "This is my Authentication
     Image & Text"          #auth_img_txt_user_id
     then the password      #password
     then "Generate OTP"    #loginGenOtpBtnUser   -> /user/user-gen-otp
  4. the OTP                #userid-otp, submit #loginUserSubmitBtnEnter,
     resend #login-user-resend-otp
  (selectors read off the live login page; they are ids, which this site has
  kept stable, and every one of them is checked before it is used.)

Safety rules are the savings login's: only a wrong CAPTCHA is retried, a
rejected password or a locked user stops at once so the card is never locked
by retries, at most 3 wrong OTPs, and the password is only ever typed into an
sbicard.com page.

The buttons enable themselves from jQuery `keyup` handlers, so every field is
typed into key by key (fill() sets the value without a keystroke and leaves
the button disabled).

Usage (login only, for testing):  .venv/bin/python -m src.card_login
"""
from __future__ import annotations

import base64
import re
import subprocess
import sys
import time
from urllib.parse import urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError

from . import config, record
from .captcha import solve as solve_captcha
from .guard import ActionNeeded, FetchError, drain_stdin, fail, first_line, read_line

USER_TAB = "#selectUserSection"
USER_SECTION = "#user-login"
USER_ID_INPUT = "#user_id"
CAPTCHA_SECTION = "#userid-login-captcha-section"
CAPTCHA_INPUT = "#captcha_input"
CAPTCHA_IMAGE = "#user-captcha-show-img"
CAPTCHA_REFRESH = "#login-page6"
CAPTCHA_ERROR = "#userid_captcha_code_error"
PROCEED_BUTTON = "#loginProceedBtnUser"
AUTH_IMAGE_SECTION = "#userid-login-select-image-section"
AUTH_IMAGE_CHECKBOX = "#auth_img_txt_user_id"
PASSWORD_SECTION = "#userid-login-password-section"
PASSWORD_INPUT = "#password"
PASSWORD_ERROR = "#userid_password_error"
GENERATE_OTP_BUTTON = "#loginGenOtpBtnUser"
OTP_SECTION = "#userid-otp-section"
OTP_INPUT = "#userid-otp"
OTP_SUBMIT_BUTTON = "#loginUserSubmitBtnEnter"
OTP_RESEND = "#login-user-resend-otp"
ERRORS = ".helper-text:visible, .error-msg:visible, [role='alert']:visible, .modal.show .modal-body:visible"
# Logged in: the site leaves /user/login for an in-app page.
LOGGED_IN_URL = re.compile(r"/creditcards/app/(?!user/(login|register|forgotpassword))", re.I)
SBICARD_HOSTS = (".sbicard.com", "sbicard.com")

MAX_CAPTCHA_ATTEMPTS = 6
MAX_WRONG_OTPS = 3
MAX_RESENDS = 2
OTP_WAIT_S = 300
OTP_DIGITS = 6

LOCKED = r"\b(locked|blocked|disabled|suspended)\b"
BAD_CREDENTIALS = (r"invalid (user|login|password|credentials)|incorrect (user ?id|password)|"
                   r"wrong password|user ?id (and|or) password|password (is )?(invalid|incorrect)|"
                   r"not registered|no record")
CAPTCHA_WRONG = r"incorrect code|captcha|verification code"
OTP_WRONG = r"(invalid|incorrect|wrong).{0,20}otp|otp.{0,30}(invalid|incorrect|wrong|does not match)"
OTP_EXPIRED = r"otp.{0,30}expired|expired.{0,20}otp"


def _visible(page: Page, selector: str) -> bool:
    loc = page.locator(selector)
    try:
        return loc.count() > 0 and loc.first.is_visible()
    except PlaywrightError:
        return False


def _type(page: Page, selector: str, text: str) -> None:
    """Type key by key: the Proceed/Generate buttons stay disabled until the
    page's own keyup handlers have seen the field filled."""
    field = page.locator(selector).first
    field.click()
    field.fill("")
    field.press_sequentially(text, delay=30)


def _check_host(page: Page) -> None:
    host = urlparse(page.url).hostname or ""
    if not host.endswith(SBICARD_HOSTS):
        fail(page, config.OUTPUT_DIR, "card-login-host",
             f"The SBI Card login page is on an unexpected site ({host}); stopped before typing the password")


def _messages(page: Page) -> str:
    """Whatever the page is complaining about, as one line."""
    out = []
    for selector in (CAPTCHA_ERROR, PASSWORD_ERROR, ERRORS):
        loc = page.locator(selector)
        for i in range(min(loc.count(), 6)):
            try:
                if loc.nth(i).is_visible():
                    text = " ".join(loc.nth(i).inner_text(timeout=1000).split())
                    if text and text not in out:
                        out.append(text)
            except PlaywrightError:
                continue
    return " ".join(out)


def _stop_for(text: str) -> None:
    """Raise for the messages that must not be retried."""
    if not text:
        return
    if re.search(LOCKED, text, re.I):
        raise ActionNeeded("SBI Card says the user is locked. Unlock it on sbicard.com, then fetch again.")
    if re.search(BAD_CREDENTIALS, text, re.I):
        raise ActionNeeded("SBI Card rejected SBICARD_USERNAME or SBICARD_PASSWORD in .env. "
                           "Stopped after one try so the login doesn't lock.")
    if re.search(r"under maintenance|temporarily unavailable|service unavailable", text, re.I):
        raise FetchError("SBI Card is temporarily unavailable. Try again later.")


def _dismiss_popups(page: Page) -> None:
    """Close the offer/app nags the site opens on top of the login form."""
    for selector in (".modal.show button.close", ".modal.show .close", "button[data-dismiss='modal']:visible",
                     "#closeBtn:visible", ".popup-close:visible"):
        loc = page.locator(selector)
        if loc.count() and loc.first.is_visible():
            try:
                loc.first.click(timeout=3000)
            except PlaywrightError:
                pass


def open_login_page(page: Page) -> None:
    """Open sbicard.com's login page and show the User ID form."""
    pauses = (10, 30)
    for attempt in range(len(pauses) + 1):
        last = attempt == len(pauses)
        try:
            response = page.goto(config.SBICARD_LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        except PlaywrightError as exc:
            if last:
                raise FetchError(f"Can't reach SBI Card ({first_line(exc, 80)}).")
            time.sleep(pauses[attempt])
            continue
        if response is not None and response.status >= 500:
            raise FetchError(f"SBI Card returned HTTP {response.status}. Try again later.")
        try:
            page.locator(f"{USER_TAB}, {USER_ID_INPUT}").first.wait_for(state="visible", timeout=45000)
            break
        except PlaywrightTimeoutError:
            if last:
                fail(page, config.OUTPUT_DIR, "card-login-page", "The SBI Card login page didn't load")
            time.sleep(pauses[attempt])
    _check_host(page)
    _dismiss_popups(page)
    if not _visible(page, USER_ID_INPUT):
        page.locator(USER_TAB).first.click(timeout=15000)
        page.locator(USER_ID_INPUT).wait_for(state="visible", timeout=20000)


def _captcha_png(page: Page) -> bytes | None:
    """The CAPTCHA image as PNG bytes: from its data: src, which the page
    fills in before it shows the box, otherwise a screenshot of the element
    (the site sometimes points the src at /user/refresh-captcha instead).
    Visibility is not required — the src is set while the box is still
    hidden, and the box only opens after "Proceed"."""
    if not page.locator(CAPTCHA_IMAGE).count():
        return None
    image = page.locator(CAPTCHA_IMAGE).first
    src = image.get_attribute("src") or ""
    if src.startswith("data:") and "," in src:
        try:
            data = base64.b64decode(src.split(",", 1)[1].strip())
            if data:
                return data
        except (ValueError, IndexError):
            pass
    try:
        return image.screenshot() if image.is_visible() else None
    except PlaywrightError:
        return None


def _captcha_src(page: Page) -> str:
    if not page.locator(CAPTCHA_IMAGE).count():
        return ""
    return page.locator(CAPTCHA_IMAGE).first.get_attribute("src") or ""


def _new_captcha(page: Page) -> None:
    """Ask for a different CAPTCHA and wait for the image to actually
    change, so the same unreadable one is not read twice."""
    before = _captcha_src(page)
    if _visible(page, CAPTCHA_REFRESH):
        try:
            page.locator(CAPTCHA_REFRESH).first.click(timeout=5000)
        except PlaywrightError:
            pass
    for _ in range(10):
        page.wait_for_timeout(500)
        if _captcha_src(page) != before:
            return


def _read_captcha(page: Page, png: bytes, attempt: int) -> str:
    """OCR first; at a terminal, fall back to showing the image and asking.
    The solver is the savings login's, trained on YONO's CAPTCHA, so it is
    only trusted here when it returns something plausible."""
    record.write_status("logging-in", f"Reading the SBI Card CAPTCHA (try {attempt})…")
    text = solve_captcha(png) or ""
    if re.fullmatch(r"[A-Za-z0-9]{4,8}", text):
        print(f"Card CAPTCHA auto-read attempt {attempt}: {text}", flush=True)
        return text
    if not sys.stdin.isatty():
        print(f"Card CAPTCHA auto-read attempt {attempt}: unreadable", flush=True)
        return ""
    path = config.OUTPUT_DIR / "card_captcha.png"
    path.write_bytes(png)
    print(f"Type the SBI Card CAPTCHA. Opening {path.relative_to(config.ROOT)}", flush=True)
    subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return read_line("Card CAPTCHA: ", hidden=False, timeout=OTP_WAIT_S) or ""


def _user_id_and_captcha(page: Page) -> None:
    """Steps 1-2: the user id, then the CAPTCHA the site asks for once
    "Proceed" has been clicked (the box is hidden until then, which is why
    this is a loop: the first turn submits the user id, the next one the
    CAPTCHA that came back with it)."""
    tried_captcha = 0
    for _ in range(MAX_CAPTCHA_ATTEMPTS + 1):
        _check_host(page)
        _dismiss_popups(page)
        if _visible(page, USER_ID_INPUT):
            _type(page, USER_ID_INPUT, config.SBICARD_USERNAME)
        if _visible(page, CAPTCHA_INPUT):
            if tried_captcha >= MAX_CAPTCHA_ATTEMPTS:
                raise FetchError(f"The SBI Card CAPTCHA could not be read in {MAX_CAPTCHA_ATTEMPTS} tries. "
                                 "Fetch again.")
            png = _captcha_png(page)
            if not png:
                fail(page, config.OUTPUT_DIR, "card-captcha-image",
                     "SBI Card asked for a CAPTCHA but its image couldn't be read")
            tried_captcha += 1
            text = _read_captcha(page, png, tried_captcha)
            if not text:
                _new_captcha(page)
                continue
            _type(page, CAPTCHA_INPUT, text)
        page.locator(PROCEED_BUTTON).first.click(timeout=15000)
        outcome, message = _proceed_outcome(page)
        if outcome == "ok":
            return
        _stop_for(message)
        if outcome == "captcha":
            print(f"SBI Card {'refused the CAPTCHA' if message else 'is asking for a CAPTCHA'}.", flush=True)
            if message:          # a refused one; an unread one is still fresh
                _new_captcha(page)
            continue
        fail(page, config.OUTPUT_DIR, "card-user-id",
             f"SBI Card didn't accept the user id{': ' + message[:80] if message else ''}")
    raise FetchError("SBI Card kept asking for the user id and CAPTCHA. Fetch again.")


def _proceed_outcome(page: Page) -> tuple[str, str]:
    """After "Proceed": ("ok", "") once the password step is up, ("captcha",
    text) when a CAPTCHA is being asked for (text empty) or was refused
    (text says so), ("unknown", text) otherwise."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if _visible(page, PASSWORD_INPUT) or _visible(page, AUTH_IMAGE_SECTION):
            return "ok", ""
        message = _messages(page)
        if message:
            _stop_for(message)
            if re.search(CAPTCHA_WRONG, message, re.I):
                return "captcha", message
            return "unknown", message
        if _visible(page, CAPTCHA_INPUT):
            return "captcha", ""
        page.wait_for_timeout(400)
    if _visible(page, CAPTCHA_INPUT):
        return "captcha", ""
    return "unknown", _messages(page)


def _password(page: Page) -> None:
    """Step 3: tick the authentication image, type the password, ask for the
    OTP. The tick is the site's own anti-phishing check — the image shown is
    the one set on the account; it is confirmed here, not inspected."""
    if _visible(page, AUTH_IMAGE_SECTION) and _visible(page, AUTH_IMAGE_CHECKBOX):
        box = page.locator(AUTH_IMAGE_CHECKBOX).first
        if not box.is_checked():
            try:
                box.check(timeout=5000)
            except PlaywrightError:
                box.click(timeout=5000, force=True)
    page.locator(PASSWORD_INPUT).first.wait_for(state="visible", timeout=20000)
    _check_host(page)
    _type(page, PASSWORD_INPUT, config.SBICARD_PASSWORD)
    record.write_status("logging-in", "Asking SBI Card for an OTP…")
    page.locator(GENERATE_OTP_BUTTON).first.click(timeout=15000)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if _visible(page, OTP_INPUT):
            return
        message = _messages(page)
        if message:
            _stop_for(message)
            fail(page, config.OUTPUT_DIR, "card-password",
                 f"SBI Card didn't accept the password step: {message[:80]}")
        page.wait_for_timeout(400)
    fail(page, config.OUTPUT_DIR, "card-otp-box", "SBI Card didn't ask for an OTP after the password")


def _otp_result(page: Page) -> str:
    """"ok" once an in-app page is open, else "wrong" / "expired" /
    "kicked" (back at the login form)."""
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if LOGGED_IN_URL.search(page.url) and not _visible(page, OTP_INPUT):
            return "ok"
        message = _messages(page)
        if message:
            if re.search(LOCKED, message, re.I) or re.search(r"attempts|exceeded", message, re.I):
                raise ActionNeeded("Too many wrong OTPs; SBI Card ended the login. Wait a while, then fetch again.")
            if re.search(OTP_EXPIRED, message, re.I):
                return "expired"
            if re.search(OTP_WRONG, message, re.I):
                return "wrong"
            _stop_for(message)
            return "wrong"
        if not _visible(page, OTP_INPUT) and _visible(page, USER_ID_INPUT):
            return "kicked"
        page.wait_for_timeout(500)
    return "wrong" if _visible(page, OTP_INPUT) else "kicked"


def _resend(page: Page) -> bool:
    if _visible(page, OTP_RESEND):
        try:
            page.locator(OTP_RESEND).first.click(timeout=5000)
            return True
        except PlaywrightError:
            return False
    return False


def _otp(page: Page) -> None:
    """Step 4. The widget sends the OTP on stdin, the same way the savings
    login takes it, so the popup's OTP box serves both logins."""
    digits = int(page.locator(OTP_INPUT).first.get_attribute("maxlength") or OTP_DIGITS)
    message = "Enter the OTP SBI Card sent to your registered mobile number."
    wrong = resends = 0
    while True:
        record.write_status("otp-needed", message, digits=digits)
        print(message, flush=True)
        drain_stdin()
        otp = read_line("SBI Card OTP (or 'resend'): ", hidden=True, timeout=OTP_WAIT_S)
        if otp is None:
            raise FetchError("No SBI Card OTP was entered within 5 minutes.")
        if otp.lower() in ("r", "resend"):
            if resends < MAX_RESENDS and _resend(page):
                resends += 1
                message = "A new SBI Card OTP was requested. Enter it when it arrives."
            else:
                message = "A new OTP can't be requested yet (wait for the timer). Enter the current one."
            continue
        if not otp.isdigit() or len(otp) != digits:
            message = f"Enter the {digits}-digit SBI Card OTP. The last entry was empty or not {digits} digits."
            continue
        _type(page, OTP_INPUT, otp)
        del otp
        page.locator(OTP_SUBMIT_BUTTON).first.click(timeout=15000)
        record.write_status("otp-checking", "Checking the SBI Card OTP…")
        result = _otp_result(page)
        if result == "ok":
            return
        if result == "kicked":
            fail(page, config.OUTPUT_DIR, "card-after-otp",
                 "SBI Card closed the OTP step and returned to the login form. Fetch again")
        if _visible(page, OTP_INPUT):
            page.locator(OTP_INPUT).first.fill("")
        if result == "expired":
            if resends < MAX_RESENDS and _resend(page):
                resends += 1
                message = "That OTP expired. A new one was sent; enter it."
                continue
            raise FetchError("The SBI Card OTP expired. Fetch again.")
        wrong += 1
        if wrong >= MAX_WRONG_OTPS:
            raise ActionNeeded(f"{wrong} wrong SBI Card OTPs; stopped so the login doesn't lock. Fetch again later.")
        message = f"That OTP was wrong (try {wrong} of {MAX_WRONG_OTPS}). Enter it again."


def login(page: Page) -> None:
    """User id, CAPTCHA, password and OTP, in the site's order. Returns once
    an in-app page is open."""
    _user_id_and_captcha(page)
    _password(page)
    _otp(page)
    record.write_status("logging-in", "Logged in to SBI Card. Opening the card…")
    _dismiss_popups(page)


def logout(page: Page) -> None:
    """Best effort: the site keeps one session per user, and leaving one open
    makes the next fetch's login ask to end it."""
    for selector in ("a[href*='logout' i]", "button:has-text('Logout')", "a:has-text('Logout')"):
        loc = page.locator(selector)
        if loc.count():
            try:
                loc.first.click(timeout=5000)
                page.wait_for_timeout(2000)
                return
            except PlaywrightError:
                continue


def run() -> str:
    """Login only (for testing); doesn't save cookies."""
    from contextlib import suppress

    from playwright.sync_api import sync_playwright

    from . import browser
    from .guard import install_page_guards
    if not config.CARD_CONFIGURED:
        raise ActionNeeded("Set SBICARD_USERNAME and SBICARD_PASSWORD in the project's .env file.")
    with sync_playwright() as p:
        b = browser.launch(p)
        context, page = browser.new_page(b)
        install_page_guards(context, page)
        try:
            open_login_page(page)
            login(page)
            return f"Logged in to SBI Card ({page.url})."
        finally:
            with suppress(Exception):
                logout(page)
            with suppress(Exception):
                context.close()
            with suppress(Exception):
                b.close()


if __name__ == "__main__":
    from .guard import run_main
    run_main(run, record.write_status, "SBI Card", config.OUTPUT_DIR)
