"""Every Google Meet selector and page-state probe used by Ollie.

The selectors and text patterns are Meet's own attribute values and
user-facing strings, kept in one module so a Meet UI change has exactly one
place to be fixed. The JavaScript probes read the payload's page control
object, window.ollieCapture.
"""

from __future__ import annotations

# Pre-join
NAME_INPUT = ('input[type="text"][aria-label="Your name"], '
              'input[type="text"][aria-label="Enter your name"], '
              'input[type="text"][autocomplete="name"]')
JOIN_BUTTON_TEXT = (
    '//button[.//span[text()="Ask to join" or text()="Ask to join anyway" '
    'or text()="Join now" or text()="Join the call now" or text()="Join anyway" '
    'or text()="Join here too"]]'
)
# Signed-out guests now land on a choice page first: a big "Continue as
# guest" button plus "Or sign in to join". The name field only appears after
# that click. Match the button text case-insensitively.
GUEST_CHOICE_BUTTON = (
    "//button[contains(translate(normalize-space(.), "
    "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), "
    "'continue as guest')] | "
    "//*[@role='button'][contains(translate(normalize-space(.), "
    "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), "
    "'continue as guest')]"
)
# Wording that only appears on the guest pre-join flow, used to tell a guest
# page from a signed-in profile that genuinely has no name field.
GUEST_PAGE_TEXTS = (
    "Enter your name to join",
    "Continue as guest",
    "Or sign in to join",
)

# Device controls (labels describe the state, so "Turn off" means currently on)
MICROPHONE_ON_SELECTOR = 'div[aria-label="Turn off microphone"], button[aria-label="Turn off microphone"]'
MICROPHONE_OFF_SELECTOR = 'div[aria-label="Turn on microphone"], button[aria-label="Turn on microphone"]'
CAMERA_ON_SELECTOR = 'div[aria-label="Turn off camera"], button[aria-label="Turn off camera"]'
CAMERA_OFF_SELECTOR = 'div[aria-label="Turn on camera"], button[aria-label="Turn on camera"]'

# In-call. A present Leave control is the authoritative "joined" signal: Meet
# captions and chat can contain arbitrary user text, including phrases like
# "the meeting has ended", so body text must never decide the call state.
LEAVE_BUTTON = ('button[jsname="CQylAd"][aria-label="Leave call"], '
                'button[aria-label="Leave call"]')
CAPTIONS_BUTTON = ('button[aria-label="Turn on captions"], '
                   'button[aria-label="Captions and translation"]')
CAPTIONS_ON_BUTTON = 'button[aria-label="Turn off captions"]'
CAPTIONS_AND_TRANSLATION_ON = 'button[aria-label="Captions and translation"][aria-pressed="true"]'
RECORDING_DIALOG_JOIN = '//button[.//span[text()="Join now"]]'
RECORDING_DIALOG_OK = ('//div[@role="alertdialog"]'
                       '//button[@data-mdc-dialog-action="ok"][.//span[text()="Join"]]')
GOT_IT_BUTTON = '//button[.//span[text()="Got it"]]'
REMOVED_OR_ENDED_ELEMENT = '.roSPhc'

# Chat panel. Unverified against live Meet until the chat-command live test;
# every chat selector lives here so a miss is a one-line fix. The toolbar
# control opens the panel ("Chat with everyone"); the panel's textarea is the
# reply input and also anchors the observed panel; each message body carries
# data-message-id.
CHAT_BUTTON = ('button[aria-label="Chat with everyone"], '
               'button[aria-label^="Chat with everyone"], '
               'button[aria-label="Open chat"], button[aria-label="Chat"]')
CHAT_INPUT = ('textarea[aria-label="Send a message"], '
              'textarea[aria-label^="Send a message"], '
              'textarea[placeholder="Send a message"], '
              'textarea[placeholder^="Send a message"]')
CHAT_PAGE_SELECTORS = {
    # The reply input; the observed root is its closest panel ancestor.
    "input": CHAT_INPUT,
    "panel": 'aside, [role="complementary"]',
    # Used when no panel ancestor matches: this many levels above the input.
    "fallbackDepth": 6,
    "message": "[data-message-id]",
    "idAttribute": "data-message-id",
    # An ancestor whose data-sender-name names the sender. Without it the
    # sender is the group header text above the message.
    "sender": "[data-sender-name]",
}
# Removal and end notices are only trusted inside Meet's own end screen or a
# dialog, never in page body text (captions and chat live there).
END_SCREEN_ELEMENTS = ('.roSPhc', 'div[role="dialog"]', 'div[role="alertdialog"]')

# Text probes
BLOCKED_TEXTS = (
    "You can't join this video call",
    "You can’t join this video call",
    "There is a problem connecting to this video call",
)
# The risk-block page and the no-host-yet page share these strings. When Meet
# shows them right after Ask to join, the join has been rejected. There is no
# extra "not started" wording on this page in a personal-Gmail meeting, so the
# two cases cannot be told apart from the DOM.
RISK_TEXTS = (
    "Your meeting is safe",
    "No one can join a meeting unless invited or admitted by the host",
    "Returning to home screen",
)
NOT_STARTED_ONLY_TEXTS = (
    "The meeting hasn't started",
    "The meeting has not started",
    "Waiting for the host to join",
    "No one has joined this meeting yet",
)
NOT_STARTED_TEXTS = (
    "You can't join this video call",
    "You can’t join this video call",
    *NOT_STARTED_ONLY_TEXTS,
)
NOT_FOUND_TEXTS = (
    "Check your meeting code",
    "Invalid video call name",
    "Your meeting code has expired",
    "The meeting code you entered doesn’t work",
    "The meeting code that you entered doesn’t work",
)
DENIED_TEXTS = (
    "Someone in the call denied your request to join",
    "Someone on the call denied your request to join",
    "Someone in the call has denied your request to join",
    "Someone on the call has denied your request to join",
    "No one responded to your request to join the call",
    "No one has responded to your request to join the call",
    "You left the meeting",
)
LOBBY_TEXTS = (
    "Asking to be let in",
    "You're in the waiting room",
    "You’re in the waiting room",
    "Waiting for the host to join",
    "Someone will let you in soon",
    "Please wait until someone lets you in",
)
REMOVED_TEXTS = (
    "You've been removed from the meeting",
    "You’ve been removed from the meeting",
)
ENDED_TEXTS = (
    "The call ended because everyone left",
    "Your host ended the meeting for everyone",
    "The meeting has ended",
    "You left the meeting",
)
UNEXPECTED_TEXTS = (
    "Something went wrong",
    "The meeting is full",
    "You can't join this call",
)

# JavaScript probes. Each expression is evaluated with execute_script.
PARTICIPANT_COUNT_JS = """
try { return window.ollieCapture ? window.ollieCapture.inMeetingCount() : -1; }
catch (e) { return -1; }
"""

# Highest in-meeting count the page has seen. The 5 s alone poll can miss a
# short visit, so the bot takes the page's own peak as well.
PARTICIPANT_PEAK_JS = """
try { return window.ollieCapture ? window.ollieCapture.peakInMeetingCount() : -1; }
catch (e) { return -1; }
"""

IN_WAITING_ROOM_JS = """
try { return window.ollieCapture ? !!window.ollieCapture.selfInWaitingRoom() : false; }
catch (e) { return false; }
"""

# The bot's own roster status: 1 in meeting, 3 waiting room, 0 not known yet.
SELF_STATUS_JS = """
try { return window.ollieCapture && window.ollieCapture.selfStatus
             ? window.ollieCapture.selfStatus() : 0; }
catch (e) { return 0; }
"""

CHAT_ATTACH_JS = """
try {
  const capture = window.ollieCapture;
  if (!capture || !capture.chat) return { ok: false, reason: "no_chat_reader" };
  return capture.chat.attach(arguments[0]);
} catch (e) { return { ok: false, reason: String(e) }; }
"""

CHAT_ATTACHED_JS = """
try { return !!(window.ollieCapture && window.ollieCapture.chat &&
                window.ollieCapture.chat.attached()); }
catch (e) { return false; }
"""

# Async: arguments[0] command id, arguments[1] timeout ms.
FORCE_SCREENSHOT_JS = """
const done = arguments[arguments.length - 1];
try {
  const capture = window.ollieCapture;
  if (!capture || !capture.forceScreenshot) { done({ ok: false, reason: "no_capture" }); return; }
  Promise.resolve(capture.forceScreenshot(arguments[0], arguments[1]))
    .then((result) => done(result || { ok: false, reason: "no_result" }))
    .catch((e) => done({ ok: false, reason: String(e) }));
} catch (e) { done({ ok: false, reason: String(e) }); }
"""

TILE_STATE_JS = """
try {
  const tile = window.ollieCapture && window.ollieCapture.tile;
  return tile ? tile.setState(arguments[0]) : null;
} catch (e) { return null; }
"""

# arguments[0] elapsed seconds, arguments[1] {bookmarks, actions}.
TILE_TICK_JS = """
try {
  const tile = window.ollieCapture && window.ollieCapture.tile;
  if (tile && tile.tick) tile.tick(arguments[0], arguments[1]);
  return true;
} catch (e) { return false; }
"""

PAGE_TEXT_JS = "return (document.body && document.body.innerText) || '';"

PAGE_URL_JS = "return location.href;"

CAPTIONS_ENABLED_JS = """
try {
  return !!document.querySelector('button[aria-label="Turn off captions"]') ||
         !!document.querySelector('button[aria-label="Captions and translation"][aria-pressed="true"]');
} catch (e) { return false; }
"""

MEDIA_SENDING_JS = """
try {
  const capture = window.ollieCapture;
  if (!capture) return { enabled: false, ws: -2, audio_worker: "unknown",
                         buffered: -1, users: -1 };
  return { enabled: !!capture.mediaEnabled,
           ws: capture.socketState(),
           audio_worker: (capture.stats && capture.stats.audioWorker) || "unknown",
           buffered: capture.bufferedAmount(),
           users: capture.inMeetingCount() };
} catch (e) { return { error: String(e) }; }
"""

WS_STATE_JS = """
try { return window.ollieCapture ? window.ollieCapture.socketState() : -2; }
catch (e) { return -3; }
"""

CAPTURE_HELLO_JS = """
try {
  const capture = window.ollieCapture;
  return { ready: !!(capture && capture.ready), ws: !!capture,
           state: capture ? capture.socketState() : -1,
           origin: location.origin, href: location.href };
} catch (e) { return { error: String(e) }; }
"""
