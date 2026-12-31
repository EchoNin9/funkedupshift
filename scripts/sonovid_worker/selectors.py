"""Every sonovid.ai URL and selector lives here and nowhere else.

When sonovid.ai changes its UI, the worker exits 6 ("ui-changed") naming the
constant that failed; fix it HERE only.

Provenance (2026-12-07): only two PUBLIC pages were loaded, unauthenticated,
once each: https://sonovid.ai/ and https://sonovid.ai/dashboard. Both are
client-rendered (Next.js) behind Cloudflare, so the logged-in app could not
be inspected. "verified" below means the link or UI string appears in that
public HTML / i18n bundle; it does NOT mean the element was seen in the app.
Everything marked `# UNVERIFIED` must be checked with the real login
(`--headed`) before the first unattended run.

Selectors use Playwright syntax; a comma-separated list matches any branch.
"""

HOST = "sonovid.ai"
BASE_URL = "https://" + HOST
HOME_URL = BASE_URL + "/"
DASHBOARD_URL = BASE_URL + "/dashboard"   # verified: public nav link + CTA target
CREATIONS_URL = BASE_URL + "/creations"   # verified: public nav link ("revisit previous generations")
PRICING_URL = BASE_URL + "/pricing"       # verified: public nav link

# --- login -----------------------------------------------------------------
# The dashboard shows the sign-in UI when logged out. "Sign in" and
# "Continue with Google" are verified UI strings; where they render is not.
LOGIN_URL = DASHBOARD_URL  # UNVERIFIED: assumes /dashboard opens the sign-in form/modal when logged out
LOGIN_OPEN_BUTTON = 'button:has-text("Sign in"), a:has-text("Sign in")'  # UNVERIFIED
LOGIN_EMAIL_INPUT = 'input[type="email"], input[placeholder="you@example.com"]'  # UNVERIFIED (placeholder string verified)
LOGIN_PASSWORD_INPUT = 'input[type="password"]'  # UNVERIFIED
# Scoped to the password form: a page-level "Sign in" button (the opener) must never match.
# If it doesn't match, the worker presses Enter in the password field instead.
LOGIN_SUBMIT = 'form:has(input[type="password"]) button[type="submit"]'  # UNVERIFIED
LOGIN_ERROR = '[role="alert"]'  # UNVERIFIED

# Present only when logged in. The credit balance is shown in the app chrome.
LOGGED_IN_MARKER = '[data-testid="credit-balance"], header :text-matches("[0-9][0-9,]* ?credits?", "i")'  # UNVERIFIED

# --- credits ---------------------------------------------------------------
# The balance element ONLY. Never the header "N credits" fallback of LOGGED_IN_MARKER: that also
# matches a plan label ("7,500 credits per month"), which would read as a balance far above the
# reserve. If this doesn't match the real app, the balance is unreadable (exit 6): fix it here.
CREDIT_BALANCE = '[data-testid="credit-balance"]'  # UNVERIFIED
# "{credits} credits" string verified in the bundle. Never matches "N credits used" (a usage count,
# not a balance). The word after "credit(s)" decides (case-sensitive, so the regexes still run re.I):
# - an uppercase letter is the next UI label glued on ("1,250 creditsTop up"): parses;
# - a lowercase letter is a different word ("credited", "creditor", "creditsusedup"): no match, so the
#   balance is unreadable (exit 6), except the allowlist "left"/"remaining" ("1,250 creditsleft").
# Never followed (after optional spaces, any case, any glue) by a usage word: "creditsSpent",
# "CREDITSUSED", "credits usedup" are usage, not a balance. "credits|credit(?!s)" (not "credits?",
# any case) stops "CREDITS" backtracking to "CREDIT" + "SUSED" to dodge that lookahead.
_USAGE_WORD = r"(?:used|usage|spent|consumed)"
_CREDITS_WORD = (r"(?:credits|credit(?!s))(?:(?=(?-i:left|remaining)(?![a-z]))|(?!(?-i:[a-z])))"
                 r"(?!\s*" + _USAGE_WORD + r")")
CREDIT_BALANCE_REGEX = r"([0-9][0-9,]*)\s*" + _CREDITS_WORD
# Balance AND plan allowance in one element, e.g. "750 / 7,500 credits" or "750 of 7,500 credits".
# Group 1 = balance, group 2 = allowance. Tried before CREDIT_BALANCE_REGEX, which on such text
# would read the allowance as the balance. "6,750 / 7,500 credits used" is used/total, NOT
# balance/allowance, so it does not match (nor does CREDIT_BALANCE_REGEX: the balance is unreadable).
CREDIT_ALLOWANCE_REGEX = r"([0-9][0-9,]*)\s*(?:/|of)\s*([0-9][0-9,]*)\s*" + _CREDITS_WORD  # UNVERIFIED: shape not seen in the app
# Any used/usage/spent/consumed in the balance element's text means it may show usage
# ("Used 6,750 / 7,500 credits", "Usage: ...", "... credits spent"), which the regexes above would
# read as balance/allowance. Fail closed: no balance, no allowance. A usage word starts after a
# non-letter ("Used6,750" is caught: letter boundaries, not \b) or, capitalised, at a camelCase
# boundary after a lowercase letter ("creditsSpent", "totalUsed"). "unused"/"unspent"/"misusage"/
# "MISUSAGE" are not usage words.
CREDIT_USAGE_REGEX = (r"(?:(?<![a-z])" + _USAGE_WORD +
                      r"|(?<=(?-i:[a-z]))(?:(?-i:U)(?:sed|sage)|(?-i:S)pent|(?-i:C)onsumed))(?![a-z])")  # UNVERIFIED: no usage text seen in the app
# Plan / period / quota wording ("7,500 credits per month", "Plus plan", "Up to 7,500 credits total")
# means the element may show the plan's allowance, not the balance. Fail closed: no balance, no
# allowance. A denylist, so it can't be complete: parse_credits also rejects any second number.
# Same word boundaries as CREDIT_USAGE_REGEX: whole words, or capitalised at a camelCase join
# ("creditsMonthly"); also glued straight onto "credit(s)" in any case, up to a lowercase letter
# or another plan word ("creditsPERMONTH", "creditsPerMonth", "creditsPermonth"; not "creditsMore" /
# "creditsProfile"), and
# a slash before a word ("credits/wk", "p/m"): a rate.
_PLAN_WORDS = ("per", "month", "months", "monthly", "mo", "pm", "year", "years", "yearly", "yr", "annual",
               "annually", "week", "weeks", "weekly", "wk", "day", "days", "daily", "every", "plan", "plans",
               "tier", "subscription", "renews", "total", "included", "includes", "allowance", "quota", "max",
               "maximum", "limit", "plus", "pro", "premium", "starter", "basic", "business", "enterprise")
_PLAN_ALT = "|".join(_PLAN_WORDS)
CREDIT_PLAN_REGEX = (r"(?:(?:(?<![a-z])(?:" + _PLAN_ALT + r")|(?<=(?-i:[a-z]))(?:" +
                     "|".join(f"(?-i:{w[0].upper()}){w[1:]}" for w in _PLAN_WORDS) + r"))(?![a-z])"
                     r"|(?:(?<=credit)|(?<=credits))(?:" + _PLAN_ALT + r")(?:(?!(?-i:[a-z]))|(?=(?:" + _PLAN_ALT +
                     r")(?![a-z])))"
                     r"|(?<![a-z])up\s+to(?![a-z])"
                     r"|/\s*[a-z])")
# A minus sign (any dash) before a number ("-50 credits", "- 50", "\u221250", "\u201350"): a debt, never
# a balance. Not after a digit or letter, so a date ("2026-12-10") or a range doesn't count; and a
# dash with a word and one space before it is a separator ("Balance \u2014 1,250 credits").
CREDIT_NEGATIVE_REGEX = r"(?<![0-9a-z])(?<![a-z]\s)[-\u2010-\u2015\u2212\ufe63\uff0d]\s*[0-9]"
# Every number in the balance element. Besides the balance (and the total in "N / M credits") there
# may be none: "1,250 left of 7,500 credits" must not read 7500.
CREDIT_NUMBER_REGEX = r"[0-9][0-9,]*"
INSUFFICIENT_CREDITS = 'text="Insufficient credits"'  # UNVERIFIED (string verified)

# --- generate --------------------------------------------------------------
GENERATE_URL = DASHBOARD_URL  # UNVERIFIED: assumes the generator lives on the dashboard
VIDEO_MODE_TAB = '[role="tab"]:has-text("Video"), button:has-text("Video")'  # UNVERIFIED; optional, clicked if present
PROMPT_INPUT = 'textarea'  # UNVERIFIED (a promptPlaceholder string exists; max 2000 chars, min 3)
GENERATE_BUTTON = 'button:has-text("Generate")'  # UNVERIFIED (string "Generate" verified)
PROMPT_MAX_CHARS = 2000  # verified: "Prompt must not exceed 2000 characters"
PROMPT_MIN_CHARS = 3  # UNVERIFIED: "min 3" seen in the public bundle, not in the app

# --- our creation on /creations ---------------------------------------------
# Verified with the real login on 2026-12-10 (JIN-16): Generate does NOT open a
# page per creation. /creations is a grid of cards, newest first. Each card
# shows an inline <video src="https://mstream.app/….mp4"> once rendered, the
# prompt cut to ~60 chars ending in "...", a "View full prompt" button (opens
# a dialog with the whole prompt), "ID: <creation id>" in a monospace span,
# and a Download button. The creation id is our render reference.
#
# The worker finds our card by the FULL prompt (normalised whitespace/case,
# read from the dialog), ignoring cards that already matched before it clicked
# Generate. Zero matches = not listed yet; more than one = ambiguous -> exit 6
# (never guess, never resubmit). Status and download checks are scoped to our
# card, so another creation on the page can't be mistaken for ours.
CREATION_CARD = 'div.grid > div:has(span.font-mono)'  # verified: grid item holding the "ID:" span
CREATION_CARD_ID = 'span.font-mono'  # verified: "ID:" label, then this span holds the id
CREATION_CARD_PROMPT = 'p.line-clamp-2'  # verified: prompt preview, "..." when cut
FULL_PROMPT_BUTTON = 'button:has-text("View full prompt")'  # verified
FULL_PROMPT_TEXT = '[role="dialog"] p'  # verified: dialog "Full Prompt" -> <p>whole prompt</p> (all <p> are joined)
FULL_PROMPT_CLOSE = '[role="dialog"] button:has-text("Close")'  # verified
CREATION_CARD_VIDEO = 'video[src]'  # verified: present when the render is done (loads a moment after the card)
CREATION_CARD_DOWNLOAD = 'button[title="Download"]'  # verified; fallback when the video src can't be fetched
CREATIONS_SCAN_LIMIT = 30  # newest cards checked on /creations

# --- render status (inside our card) ---------------------------------------
# Regexes searched in OUR card's text with the prompt preview removed (a prompt may contain these words).
# A card still showing the in-progress wording is never READY, even if it already shows a preview video.
RENDER_IN_PROGRESS_TEXT = r"generating"  # UNVERIFIED (string "Generating..." verified on the site)
RENDER_FAILED_TEXT = r"generation failed|failed to generate"  # UNVERIFIED

# --- challenge / bot-check markers (pure detection, see challenge.py) ------
CHALLENGE_IFRAME_SRC = (
    "google.com/recaptcha", "recaptcha.net", "hcaptcha.com",
    "challenges.cloudflare.com", "turnstile",
)
CHALLENGE_SELECTORS = (
    'iframe[src*="recaptcha"]', 'iframe[src*="hcaptcha"]', 'iframe[src*="challenges.cloudflare.com"]',
    ".cf-turnstile", "#challenge-form", "#cf-challenge-running", ".g-recaptcha", ".h-captcha",
)
CHALLENGE_TEXT = (
    "verify you are human", "verifying you are human", "are you a robot", "i'm not a robot",
    "checking your browser", "checking if the site connection is secure", "unusual traffic",
    "complete the security check", "press and hold", "attention required",
)
CHALLENGE_TITLES = ("just a moment", "attention required", "access denied")
CHALLENGE_STATUS = (403, 429)

# Elements healthcheck expects on GENERATE_URL when logged in.
HEALTHCHECK_SELECTORS = {
    "PROMPT_INPUT": PROMPT_INPUT,
    "GENERATE_BUTTON": GENERATE_BUTTON,
    "CREDIT_BALANCE": CREDIT_BALANCE,
}
