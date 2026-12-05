"""Settings. Credentials are read from the environment (loaded from .env) and
are never printed or written anywhere by this project."""
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "output"
SESSION_FILE = OUTPUT_DIR / "session.json"
load_dotenv(ROOT / ".env")

# The old retail.onlinesbi.sbi login now redirects here.
LOGIN_URL = os.environ.get("SBI_LOGIN_URL", "https://yonoretail.sbi.bank.in/registration/welcome")
SBI_USERNAME = os.environ.get("SBI_USERNAME", "")
SBI_PASSWORD = os.environ.get("SBI_PASSWORD", "")

# --- the credit card --------------------------------------------------------
# The card is opened from inside the YONO session, through the top menu's
# Cards > "Manage Credit Card" (see src/card_yono.py): one site, one login,
# the same SBI_USERNAME and SBI_PASSWORD, one OTP, like every other bank here.
#
# The keys below are a fallback for the day YONO stops carrying the session
# over to the card site. Set them and the fetch logs in to sbicard.com
# directly instead (src/card_login.py); left empty, nothing else is needed.
SBICARD_LOGIN_URL = os.environ.get("SBICARD_LOGIN_URL", "https://www.sbicard.com/creditcards/app/user/login")
SBICARD_USERNAME = os.environ.get("SBICARD_USERNAME", "")
SBICARD_PASSWORD = os.environ.get("SBICARD_PASSWORD", "")
CARD_OWN_LOGIN = bool(SBICARD_USERNAME and SBICARD_PASSWORD)

# Which halves of the fetch run. Both default to on; SBI_SKIP_CARD=1 reads the
# savings account only, SBI_CARD_ONLY=1 the card only.
SKIP_CARD = os.environ.get("SBI_SKIP_CARD") == "1"
CARD_ONLY = os.environ.get("SBI_CARD_ONLY") == "1"
# SBI_FULL_HISTORY=1 (the sbi-fetch-all command): read every savings row YONO
# still shows, not only down to the first rows already saved. Rows already
# saved are not duplicated: each row is saved under an id made from its content.
FULL_HISTORY = os.environ.get("SBI_FULL_HISTORY") == "1" or "--all" in sys.argv[1:]
