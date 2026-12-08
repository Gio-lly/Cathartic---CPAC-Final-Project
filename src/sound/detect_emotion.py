# ============================================================================
# detect_emotion.py
# 
# RUN THIS SCRIPT TO START THE EMOTION DETECTION.
# 
# Listens over OSC for incoming text prompts from Processing (OSC_RECV_PORT), 
# classifies their emotional content with the GoEmotions model, and forwards 
# the result to two downstream consumers via EmotionSmoother instances (see emotion_smoother.py):
#
#   1. Processing (visuals) — smoothed per-emotion float values are sent as
#      OSC messages (`/emotion/<name> <value>`) on OSC_SEND_PORT, driving
#      the visuals in real time.
#   2. Lightning.ai (audio) — emotion values are converted into weighted
#      music-generation prompts (emotions_to_prompt.py) and sent as JSON
#      over a WebSocket to a Lightning.ai GPU instance running Magenta
#      RealTime, which synthesizes audio live from those prompts.
#
# Receives text over OSC on OSC_RECV_PORT (from Processing).
# ============================================================================

# ----------------------------------------------------------------------------
# Imports
# ----------------------------------------------------------------------------
import json

from pythonosc import dispatcher, osc_server, udp_client
from transformers import pipeline

from emotion_smoother import EmotionSmoother
from translate_italian_prompt import translate_it_to_en

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------
# Copy the "PROMPT WS" line printed by the tunnel cell of inference_v5.ipynb
# (it also ends up in ~/cathartic_prompt_ws_url.txt on Lightning). Note the
# /ws/prompt path: since v5 everything goes through one tunnel.
LIGHTNING_WS_URL = "wss://cant-limit-inherited-gpl.trycloudflare.com/ws/prompt"

OSC_IP = "127.0.0.1"
OSC_SEND_PORT = 9000   # Smoothed emotion values -> Processing (visuals)
OSC_RECV_PORT = 12001  # Incoming text prompts from Processing

# Set to True if Processing sends the visitor's text in Italian: it is then
# translated to English (opus-mt-it-en via CTranslate2, see
# translate_italian_prompt.py) before being scored by the GoEmotions
# classifier below, which only understands English.
TRANSLATE_FROM_ITALIAN = True

# Set to True to log every [WS] connection/send event to Lightning.ai
# (noisy: a retry line every 3s while disconnected, plus one line per
# prompt send). Off by default to keep the console clean.
VERBOSE_WS_LOGS = False

# True: the audio jumps to the new emotion as soon as a text arrives (then
# holds and fades like the visuals). False: the audio also rises over
# ASCENT_DURATION_S. With False, the flush on new text regenerates music
# that still has (almost) the OLD emotion, and the new one only fades in
# over 20 s: this was the main cause of the "music changes too late" issue.
AUDIO_SNAP_ON_NEW_TEXT = True

# One full emotion pulse plays out as three phases, back to back:
#   ascent (rises to the target) -> hold (sits idle at the peak) -> descent
#   (fades back to neutral). The phase durations below are the source of
#   truth; rates and IDLE_TIMEOUT are derived from them.
ASCENT_DURATION_S = 20.0   # how fast a new emotion takes over
HOLD_DURATION_S = 60.0     # how long it sits at the peak before fading
DESCENT_DURATION_S = 40.0  # how slowly it fades back to neutral once idle (2x ascent)
PARTICLES_DURATION_S = ASCENT_DURATION_S + HOLD_DURATION_S + DESCENT_DURATION_S  # 60s total

# Speed of change (units per second): value range is 0.0-1.0, so rate =
# 1 / duration to cross the full range in that many seconds.
ASCENT_RATE = 1.0 / ASCENT_DURATION_S
DESCENT_RATE = 1.0 / DESCENT_DURATION_S
# IDLE_TIMEOUT counts from the same instant ascent starts, so it must cover
# both the ascent and the hold for the hold to actually happen before descent.
IDLE_TIMEOUT = ASCENT_DURATION_S + HOLD_DURATION_S

MODEL_NAME = "SamLowe/roberta-base-go_emotions"

# ----------------------------------------------------------------------------
# Model loading
# ----------------------------------------------------------------------------
print("Loading model...")
emotion_classifier = pipeline(
    "text-classification",
    model=MODEL_NAME,
    return_all_scores=True,
    top_k=None,
    device="cpu"  # MPS gives broken/near-neutral scores for this model on Apple Silicon
)
print("Model loaded.")

# Warm-up: the translator is loaded lazily and the first classifier call is
# slow, so without this the FIRST visitor prompt pays several extra seconds.
if TRANSLATE_FROM_ITALIAN:
    translate_it_to_en("Ciao, come stai?")
emotion_classifier("Hello, how are you?")
print("Warm-up done.")

# ----------------------------------------------------------------------------
# Output destinations
#
# Two EmotionSmoother instances share the same emotion classification, but
# smooth and forward it to different consumers:
#   - `smoother`           -> OSC to Processing (visuals)
#   - `smoother_lightning` -> WebSocket prompts to Lightning.ai (audio)
# ----------------------------------------------------------------------------
osc_sender = udp_client.SimpleUDPClient(OSC_IP, OSC_SEND_PORT)

# Sent once on startup, for convenience: this way Config.PARTICLES_DURATION
# in Processing doesn't have to be kept in sync by hand whenever the phase
# durations above change.
osc_sender.send_message("/config/particles_duration", PARTICLES_DURATION_S * 1000)

smoother = EmotionSmoother(
    osc_sender,
    active_rate=ASCENT_RATE,
    idle_rate=DESCENT_RATE,
    idle_timeout=IDLE_TIMEOUT
)
smoother.start()

smoother_lightning = EmotionSmoother(
    client=None,
    active_rate=ASCENT_RATE,
    idle_rate=DESCENT_RATE,
    idle_timeout=IDLE_TIMEOUT,
    prompt_ws_url=LIGHTNING_WS_URL,
    prompt_interval= 1.5,  # Just under Magenta's 2s chunk length, so each new chunk can start with a fresh prompt
    verbose_ws=VERBOSE_WS_LOGS,
    snap_on_input=AUDIO_SNAP_ON_NEW_TEXT
)
smoother_lightning.start()

# ----------------------------------------------------------------------------
# Emotion analysis
# ----------------------------------------------------------------------------
def analyze_emotions(text):
    """Run the GoEmotions classifier on `text` and return {label: score}."""
    scores = emotion_classifier(text)[0]
    scores = {d["label"]: round(float(d["score"]), 2) for d in scores}
    #print(f"         > Rounded Scores: {scores}")
    return scores

# ----------------------------------------------------------------------------
# OSC message handler
# ----------------------------------------------------------------------------
def osc_text_handler(*args):
    """Handle an incoming `/text` OSC message: classify and forward it."""
    text = args[1]
    # Processing sends the text as a UTF-8 blob (bytes) so accents survive on every OS
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", errors="replace")
    print(f"[Server] Received: '{text}'")

    if TRANSLATE_FROM_ITALIAN:
        text = translate_it_to_en(text)

    new_emotions = analyze_emotions(text)

    smoother.set_target(new_emotions)
    smoother_lightning.set_target(new_emotions)

    # Send the new weights AND the flush in one message, right now: the
    # server applies the weights first, then drops the queued audio, so the
    # first regenerated chunk already has the new emotion. (Before, the
    # flush was sent alone, before the new weights: the regenerated chunk
    # still had the old style.)
    smoother_lightning.send_now(flush=True)
    print("[FLUSH] New prompt + flush sent to Lightning.")

    top = sorted(new_emotions.items(), key=lambda x: x[1], reverse=True)[:2]
    if TRANSLATE_FROM_ITALIAN:
        print(f"         > Translated: '{text}'")
    print(f"         > Detected emotions: {new_emotions}")
    print(f"         > Targets: {top}")

# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
if __name__ == "__main__":
    disp = dispatcher.Dispatcher()
    disp.map("/text", osc_text_handler)
    server = osc_server.ThreadingOSCUDPServer((OSC_IP, OSC_RECV_PORT), disp)

    print(f"Server listening on {OSC_RECV_PORT}. Sending visuals OSC on {OSC_SEND_PORT}, "
          f"audio prompts via WebSocket to {LIGHTNING_WS_URL}")
    server.serve_forever()
