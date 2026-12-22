import os

import re

import sys

import json

import math

import shutil

import tempfile

import subprocess

import unicodedata

from typing import List, Dict, Any, Optional, Tuple, Callable
from hinglish_transliterator import to_hinglish_sentence, transliterate_word, is_devanagari, clean_foreign_unicode

from dotenv import load_dotenv



if sys.platform == "win32":

    try:

        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    except Exception:

        pass



from youtube_heatmap import extract_heatmap, generate_clip_windows, get_window_intensity_score

from visual_detector import VisualDynamicsAnalyzer

from prosody_detector import ProsodyDynamicsAnalyzer



load_dotenv()



# ==============================================================================

# CONFIGURATION & CONSTANTS

# ==============================================================================

DEFAULT_CLIP_DURATION = 45  # seconds

MIN_CLIP_DURATION = 15

MAX_CLIP_DURATION = 90

DEFAULT_TOP_CANDIDATES = 10

FINAL_TOP_MOMENTS = 3



# Multi-Factor Weights for Smart Detector 2.0

WEIGHT_SEMANTIC_HOOK = 0.40      # Semantic hook, curiosity, narrative completeness

WEIGHT_DYNAMIC_AUDIO = 0.30      # Relative dynamic energy surge & excitement peaks

WEIGHT_SOCIAL_COMMENTS = 0.20    # YouTube comment timestamp mentions

WEIGHT_SPEECH_PACING = 0.10      # Conversational density (WPM)



# Adaptive weights when YouTube 'Most Replayed' Heatmap is available

WEIGHT_HEATMAP_ACTIVE = 0.30

WEIGHT_SEMANTIC_WITH_HEATMAP = 0.35

WEIGHT_AUDIO_WITH_HEATMAP = 0.25

WEIGHT_PACING_WITH_HEATMAP = 0.10



# Rebalanced weights when video has no comment timestamps

WEIGHT_SEMANTIC_NO_COMMENTS = 0.50

WEIGHT_AUDIO_NO_COMMENTS = 0.35

WEIGHT_PACING_NO_COMMENTS = 0.15



# Common viral hook patterns and curiosity indicators

HOOK_QUESTION_WORDS = {

    "why", "how", "what", "who", "when", "where", "which", "whose",

    "can", "could", "would", "should", "is", "are", "do", "did", "does",

    "will", "have", "has", "tell"

}



HOOK_TRIGGERS = [

    r"\bthe truth (?:about|is)\b",

    r"\bi (?:never|always|finally|realized|discovered)\b",

    r"\bnobody (?:knows|tells you|realized)\b",

    r"\b(?:insane|crazy|impossible|unbelievable|shocking|secret|warning)\b",

    r"\b(?:best|worst|biggest|greatest|most)\b",

    r"\b(?:money|million|billion|dollar|dollars|cash)\b",

    r"\b(?:mistake|problem|danger|ruined|destroyed|killed|died|won|lost)\b",

    r"\b(?:agree|disagree|better than|worse than|compare|goat)\b",

    r"\b(?:actually|honestly|listen|look|wait|stop)\b",

    r"\b(?:how to|secret to|way to)\b",

    r"\b(?:don't|never|stop doing)\b",

]





# ==============================================================================

# AUDIO EXTRACTION UTILITY

# ==============================================================================

def extract_audio_pcm(video_path: str, output_wav_path: str, sample_rate: int = 16000) -> bool:

    """

    Extract video audio to a clean 16kHz mono WAV file using FFmpeg.

    Ensures seamless and fast compatibility with librosa and Whisper.

    """

    cmd = [

        "ffmpeg",

        "-y",

        "-i", video_path,

        "-vn",

        "-acodec", "pcm_s16le",

        "-ar", str(sample_rate),

        "-ac", "1",

        output_wav_path

    ]

    try:

        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)

        return True

    except subprocess.CalledProcessError as e:

        print(f"[MomentDetector] Audio extraction failed: {e.stderr.decode('utf-8', errors='ignore')}")

        return False

    except Exception as e:

        print(f"[MomentDetector] Audio extraction error: {e}")

        return False





# ==============================================================================

# SPEECH TRANSCRIPTION (WHISPER SINGLETON)

# ==============================================================================

_CACHED_WHISPER_MODEL = None



def get_cached_whisper_model():

    """Module-level cached faster-whisper singleton for fast repeated inference."""

    global _CACHED_WHISPER_MODEL

    if _CACHED_WHISPER_MODEL is None:

        try:

            from faster_whisper import WhisperModel

            print("  -> Initializing and caching faster-whisper (base model, CPU)...")

            _CACHED_WHISPER_MODEL = WhisperModel("base", device="cpu", compute_type="int8")

        except Exception as e:

            print(f"  -> Could not initialize faster-whisper: {e}")

            _CACHED_WHISPER_MODEL = False

    return _CACHED_WHISPER_MODEL if _CACHED_WHISPER_MODEL is not False else None





def transcribe_audio_gemini_hinglish(temp_wav: str) -> List[Dict[str, Any]]:
    """Native Gemini Flash audio transcription for 100% natural Roman Hinglish."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not gemini_key or len(gemini_key) < 15:
        return []

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=gemini_key)
        with open(temp_wav, "rb") as f:
            audio_bytes = f.read()

        prompt = (
            "You are an expert audio transcriber specializing in Indian gaming streams and conversational Hinglish (Hindi written in Roman / English alphabet).\n"
            "Transcribe the speech in this audio accurately into Roman Hinglish.\n\n"
            "CRITICAL REQUIREMENTS:\n"
            "1. Output language MUST be Roman Hinglish (English alphabet only, A-Z, a-z).\n"
            "   Example: 'Bhai dekh kya bacha hoon main literally, jump nahi ho raha tha!'\n"
            "2. NEVER use Devanagari script (NO Hindi characters) and NEVER output foreign scripts.\n"
            "3. Keep standard gaming words in English (e.g. 'jump', 'circle', 'angle', 'bro', 'bhai', 'op', 'surface', 'clutch', 'kill').\n"
            "4. Transcribe the ENTIRE duration of the audio clip from beginning to end. DO NOT stop after the first sentence or first 10-15 seconds. Cover all spoken commentary through to the very end.\n"
            "5. Return a valid JSON object matching this schema:\n"
            "{\n"
            '  "segments": [\n'
            '    {\n'
            '      "start": 0.0,\n'
            '      "end": 2.5,\n'
            '      "text": "Bhai dekh kya bacha hoon main",\n'
            '      "words": [\n'
            '        {"word": "BHAI", "start": 0.0, "end": 0.4},\n'
            '        {"word": "DEKH", "start": 0.45, "end": 0.8}\n'
            '      ]\n'
            '    }\n'
            '  ]\n'
            '}\n'
            "Timestamps must be accurate in seconds relative to audio start."
        )

        # Try multiple Gemini models in order of audio capability & quota resilience
        response = None
        for model_name in ["gemini-flash-latest", "gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"]:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[
                        types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav"),
                        prompt
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json"
                    )
                )
                if response and response.text:
                    break
            except Exception as m_err:
                continue

        if not response or not response.text:
            return []

        data = json.loads(response.text)
        raw_segs = data.get("segments", [])
        clean_segs = []
        for s in raw_segs:
            raw_text = clean_foreign_unicode(s.get("text", "")).strip()
            if raw_text and any(c.isalnum() for c in raw_text):
                s_st = round(float(s.get("start", 0.0)), 2)
                s_et = round(float(s.get("end", 0.0)), 2)
                w_items = []
                for w in s.get("words", []):
                    w_word = clean_foreign_unicode(str(w.get("word", ""))).strip().upper()
                    if w_word and any(c.isalnum() for c in w_word):
                        w_start = round(float(w.get("start", s_st)), 2)
                        w_end = round(float(w.get("end", s_et)), 2)
                        if (w_end - w_start) > 0.80:
                            w_end = round(w_start + 0.65, 2)
                        w_items.append({
                            "word": w_word,
                            "start": w_start,
                            "end": w_end
                        })
                # If word array was empty, synthesize word timings from segment
                if not w_items:
                    toks = raw_text.split()
                    if toks:
                        dur_per = max(0.2, (s_et - s_st) / len(toks))
                        for ti, tok in enumerate(toks):
                            tok_c = clean_foreign_unicode(tok).strip().upper()
                            if tok_c and any(c.isalnum() for c in tok_c):
                                w_items.append({
                                    "word": tok_c,
                                    "start": round(s_st + ti * dur_per, 2),
                                    "end": round(min(s_et, s_st + (ti + 1) * dur_per), 2)
                                })
                clean_segs.append({
                    "start": s_st,
                    "end": s_et,
                    "text": raw_text,
                    "words": w_items
                })

        if clean_segs:
            print(f"  -> Successfully transcribed {len(clean_segs)} segments via Gemini 2.0 Flash native audio!")
        return clean_segs
    except Exception as e:
        print(f"  -> Gemini native audio transcription notice: {e}")
        return []


def transcribe_audio_groq(audio_path: str, subtitle_language: str = "hinglish") -> List[Dict[str, Any]]:
    """Groq Cloud Whisper Large V3 + Groq LLM Hinglish transliteration with word timestamps."""
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if not groq_key:
        return []

    file_to_send = audio_path
    mp3_path = audio_path + ".groq_temp.mp3"
    try:
        file_size_mb = os.path.getsize(audio_path) / (1024 * 1024)
        if file_size_mb > 20.0 or not audio_path.lower().endswith(".wav"):
            subprocess.run(
                ["ffmpeg", "-y", "-i", audio_path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "192k", mp3_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True
            )
            file_to_send = mp3_path
    except Exception:
        file_to_send = audio_path

    try:
        from groq import Groq
        client = Groq(api_key=groq_key)
        lang_mode = (subtitle_language or "hinglish").lower().strip()
        gaming_prompt = "Oye bhai dekh kya bacha hoon main! Literally jump nahi ho raha tha is surface pe, bhagja bhagja!"
        whisper_lang = "en" if lang_mode == "english" else "hi"
        whisper_prompt = None if lang_mode == "english" else gaming_prompt

        with open(file_to_send, "rb") as f:
            resp = client.audio.transcriptions.create(
                file=(os.path.basename(file_to_send), f.read()),
                model="whisper-large-v3",
                response_format="verbose_json",
                timestamp_granularities=["word", "segment"],
                prompt=whisper_prompt,
                language=whisper_lang
            )

        data = resp.model_dump() if hasattr(resp, "model_dump") else dict(resp)
        raw_words = data.get("words", [])
        raw_segs = data.get("segments", [])
        if not raw_segs and not raw_words:
            return []

        # Build clean word-level transcription with exact Whisper acoustic timestamps
        all_clean_words = []
        for w in raw_words:
            raw_w = clean_foreign_unicode(str(w.get("word", ""))).strip()
            if raw_w and any(c.isalnum() for c in raw_w):
                w_st = round(float(w.get("start", 0.0)), 2)
                w_et = round(float(w.get("end", 0.0)), 2)
                # Filter microscopic glitch/hallucination tokens (< 0.05s)
                if (w_et - w_st) < 0.05:
                    continue
                # Cap single word duration so it never freezes across speech pauses/silences
                if (w_et - w_st) > 0.80:
                    w_et = round(w_st + 0.65, 2)
                if lang_mode == "english":
                    w_clean = raw_w.upper()
                else:
                    w_clean = transliterate_word(raw_w).strip().upper()
                if w_clean and any(c.isalnum() for c in w_clean):
                    all_clean_words.append({
                        "word": w_clean,
                        "start": w_st,
                        "end": w_et
                    })

        final_segs = []
        if all_clean_words:
            # Group all acoustic words into natural 2-4 word kinetic phrase cards with full continuous timestamps
            current_chunk = []
            for cw in all_clean_words:
                if not current_chunk:
                    current_chunk.append(cw)
                else:
                    time_gap = cw["start"] - current_chunk[-1]["end"]
                    if len(current_chunk) >= 4 or time_gap > 1.2:
                        final_segs.append({
                            "start": current_chunk[0]["start"],
                            "end": current_chunk[-1]["end"],
                            "text": " ".join([w["word"] for w in current_chunk]),
                            "words": list(current_chunk)
                        })
                        current_chunk = [cw]
                    else:
                        current_chunk.append(cw)
            if current_chunk:
                final_segs.append({
                    "start": current_chunk[0]["start"],
                    "end": current_chunk[-1]["end"],
                    "text": " ".join([w["word"] for w in current_chunk]),
                    "words": list(current_chunk)
                })
        elif raw_segs:
            for s in raw_segs:
                s_start = round(float(s.get("start", 0.0)), 2)
                s_end = round(float(s.get("end", 0.0)), 2)
                raw_text = clean_foreign_unicode(s.get("text", "")).strip()
                if raw_text and any(c.isalnum() for c in raw_text):
                    final_segs.append({
                        "start": s_start,
                        "end": s_end,
                        "text": transliterate_word(raw_text).upper(),
                        "words": []
                    })

        if final_segs:
            mode_lbl = "English" if lang_mode == "english" else "Roman Hinglish"
            print(f"  -> Transcribed {len(final_segs)} {mode_lbl} segments ({len(all_clean_words)} words) with Groq Whisper Large V3.")
        return final_segs
    except Exception as g_err:
        print(f"  -> Groq transcription error: {g_err}")
        return []
    finally:
        if os.path.exists(mp3_path):
            try:
                os.remove(mp3_path)
            except Exception:
                pass


def transcribe_video_audio(video_or_audio_path: str, subtitle_language: str = "hinglish") -> List[Dict[str, Any]]:
    """
    Transcribe audio with segment/word timestamps for Vakiogiri kinetic subtitles.
    1. Gemini 2.5 Flash Native Audio (if GEMINI_API_KEY valid)
    2. Groq Whisper Large V3 + Groq LLM Hinglish (Ultra-fast, studio accuracy, 0% hallucinations)
    3. Local faster-whisper (Offline fallback)
    """
    print("[Smart Detector 2.0] Transcribing speech for semantic hooks & boundary alignment...")
    lang_mode = (subtitle_language or "hinglish").lower().strip()
    print(f"  -> Transcribing speech in '{lang_mode}' mode for Vakiogiri animated subtitles...")

    # Extract clean 16kHz mono WAV first
    temp_fd, temp_wav = tempfile.mkstemp(prefix="transcribe_audio_", suffix=".wav")
    os.close(temp_fd)

    try:
        # Extract audio with vocal-preserving filter (gentle rumble removal + loudnorm, NO destructive noise gating)
        extract_cmd = [
            "ffmpeg", "-y", "-i", video_or_audio_path,
            "-af", "highpass=f=80,lowpass=f=7500,loudnorm=I=-16:TP=-1.5:LRA=11",
            "-vn", "-ac", "1", "-ar", "16000", temp_wav
        ]
        subprocess.run(extract_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    except Exception:
        # Fallback to direct raw extraction if filter is not supported
        try:
            extract_cmd = [
                "ffmpeg", "-y", "-i", video_or_audio_path,
                "-vn", "-ac", "1", "-ar", "16000", temp_wav
            ]
            subprocess.run(extract_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        except Exception as e:
            print(f"  -> Error extracting audio for transcription: {e}")
            if os.path.exists(temp_wav):
                try:
                    os.remove(temp_wav)
                except Exception:
                    pass
            return []

    try:
        # Tier 1: Groq Cloud Whisper Large V3 (Studio ground-truth timestamps, zero hallucination)
        groq_segs = transcribe_audio_groq(temp_wav, subtitle_language=lang_mode)
        if groq_segs:
            return groq_segs

        # Tier 2: Gemini 2.0 Flash Native Audio (Hinglish transliterated fallback)
        if lang_mode in ["hinglish", "auto"]:
            gemini_segs = transcribe_audio_gemini_hinglish(temp_wav)
            if gemini_segs:
                return gemini_segs

        # Tier 3: Local faster-whisper
        model = get_cached_whisper_model()
        if model is not None:
            if lang_mode == "english":
                w_segs, _ = model.transcribe(temp_wav, beam_size=5, language="en", word_timestamps=True, vad_filter=True)
                raw_segs = list(w_segs)
            else:
                w_segs, _ = model.transcribe(temp_wav, beam_size=5, language="hi", word_timestamps=True, vad_filter=True)
                raw_segs = list(w_segs)

            local_segs = []
            for s in raw_segs:
                text_clean = clean_foreign_unicode(to_hinglish_sentence(s.text.strip())).strip()
                if text_clean and any(c.isalnum() for c in text_clean):
                    w_items = []
                    if getattr(s, "words", None):
                        for w in s.words:
                            w_raw = clean_foreign_unicode(w.word.strip())
                            if w_raw and any(c.isalnum() for c in w_raw):
                                w_h = transliterate_word(w_raw).upper()
                                w_items.append({
                                    "start": round(float(w.start), 2),
                                    "end": round(float(w.end), 2),
                                    "word": w_h
                                })
                    local_segs.append({
                        "start": round(float(s.start), 2),
                        "end": round(float(s.end), 2),
                        "text": text_clean,
                        "words": w_items
                    })
            if local_segs:
                print(f"  -> Transcribed {len(local_segs)} segments via local faster-whisper.")
                return local_segs
    except Exception as err:
        print(f"  -> Speech transcription pipeline notice: {err}")
    finally:
        if temp_wav and os.path.exists(temp_wav):
            try:
                os.remove(temp_wav)
            except Exception:
                pass

    return []


# ==============================================================================
# SENTENCE & SILENCE BOUNDARY SNAPPING (NO MID-SENTENCE CUTS)
# ==============================================================================



DANGLING_END_WORDS = {
    # English
    "and", "or", "but", "so", "because", "that", "to", "with", "if", "when", 
    "like", "uh", "um", "the", "a", "an", "then", "which", "who", "whom", "where",
    "as", "for", "of", "in", "on", "at", "by", "from", "about", "into", "onto",
    "just", "my", "your", "our", "their", "his", "her", "its", "this", "these",
    "is", "are", "was", "were", "be", "been", "being", "have", "has", "had",
    "will", "would", "shall", "should", "can", "could", "may", "might", "must",
    "not", "no", "very", "too", "more", "most", "than", "up", "out", "off", "down",
    # Hindi / Hinglish
    "ki", "ke", "ka", "ko", "se", "aur", "ya", "par", "pe", "toh", "to",
    "agar", "jab", "kyunki", "kyuki", "matlab"
}



DANGLING_START_WORDS = {
    # English
    "and", "but", "or", "so", "because", "then", "which", "also", "plus",
    "yet", "however", "though", "well", "like", "actually", "basically",
    "now", "furthermore", "moreover", "anyway", "since", "until", "unless",
    # Hindi / Hinglish
    "toh", "to", "aur", "isliye", "fir", "phir", "lekin", "par", "magar",
    "kyunki", "kyuki", "jabki", "waise", "waisebhi", "matlab", "yani",
    "jaise", "jaisi", "agar", "tab", "tabhi", "phirbhi", "firbhi"
}



def is_true_sentence_starter(segment: Dict[str, Any], prev_segment: Optional[Dict[str, Any]] = None) -> bool:

    """Checks if a segment is a natural sentence beginning rather than a trailing thought."""

    text = segment.get("text", "").strip()

    if not text:

        return False



    words = text.split()

    if not words:

        return False



    first_word_raw = words[0].strip(".,!?;:\"'-()[]{}")

    first_word = first_word_raw.lower()



    # Rule 1: Never start on a dangling conjunction, preposition, or weak filler word

    if first_word in DANGLING_START_WORDS or first_word in DANGLING_END_WORDS:

        return False



    # Rule 1B: Words ending in '-ing' (participial clauses) cannot start a standalone short

    if first_word.endswith("ing") and len(first_word) > 4:

        return False



    # Rule 1C: Passive/past participle fragments without subject cannot start a clip

    if first_word in {

        "conjured", "fabricated", "given", "taken", "made", "done", "seen", "born",

        "known", "called", "told", "asked", "forced", "left", "found", "built"

    }:

        return False



    # Rule 1D: Dependent subordinate clauses (because, if, when, while) cannot start standalone clips

    if first_word in {"because", "if", "when", "although", "while", "as", "since", "until", "unless"}:

        return False



    # Rule 1E: If prev_segment starts with a subordinate conjunction (because, if...) and has no final punctuation,

    # current segment is its resolution and cannot be an isolated clip start

    if prev_segment:

        p_words = prev_segment.get("text", "").strip().split()

        if p_words:

            p_first = p_words[0].strip(".,!?;:\"'-()[]{}").lower()

            if p_first in {"because", "if", "when", "although", "while", "since"}:

                p_text = prev_segment.get("text", "").strip()

                if not p_text.endswith((".", "!", "?")):

                    return False



    # Rule 2: Must begin with a capitalized letter (indicating new sentence)

    if not first_word_raw or not first_word_raw[0].isupper():

        return False



    # Rule 3: If prev_segment exists, verify clean sentence end or silence break

    if prev_segment:

        prev_text = prev_segment.get("text", "").strip()

        if prev_text and prev_text[-1] in {".", "!", "?"}:

            return True

        if (segment["start"] - prev_segment["end"]) >= 0.35:

            return True

        # If no silence gap and prev segment didn't end with sentence punctuation, reject

        return False



    return True



def is_clean_sentence_ender(segment: Dict[str, Any], next_segment: Optional[Dict[str, Any]] = None) -> bool:

    """Checks if segment ends with a complete thought, avoiding dangling prepositions/conjunctions/verbs."""

    text = segment.get("text", "").strip()

    if not text:

        return False



    words = text.split()

    if not words:

        return False



    last_word_raw = words[-1].strip(".,!?;:\"'-()[]{}")

    last_word = last_word_raw.lower()



    # Rule 1: Cannot end on a dangling word

    if last_word in DANGLING_END_WORDS or last_word in DANGLING_START_WORDS:

        return False



    # Rule 1B: Dependent clauses starting with "because", "since", "although" cannot end without terminal punctuation

    first_w = words[0].strip(".,!?;:\"'-()[]{}").lower()

    if first_w in {"because", "since", "although"} and not text.endswith((".", "!", "?")):

        return False



    # Rule 2: If text ends with punctuation (. ! ?) and last word isn't dangling, it's clean

    if text[-1] in {".", "!", "?"}:

        return True



    # Rule 3: If next segment begins with a capitalized letter (new sentence starter) and current last word is complete

    if next_segment:

        next_text = next_segment.get("text", "").strip()

        next_words = next_text.split()

        if next_words:

            next_first = next_words[0].strip(".,!?;:\"'-()[]{}")

            if next_first and next_first[0].isupper() and next_first.lower() not in DANGLING_START_WORDS:

                return True



    if next_segment is None:

        return True



    return False



def trace_narrative_context_for_peak(

    peak_time: float,

    segments: List[Dict[str, Any]],

    total_duration: float,

    target_duration: float = DEFAULT_CLIP_DURATION,

    min_duration: float = MIN_CLIP_DURATION,

    max_duration: float = MAX_CLIP_DURATION

) -> Tuple[float, float]:

    """

    Backward Narrative Context Reconstruction:

    Traces backward from a climax/peak timestamp to find the true story inception point,

    then bounds forward to complete the resolution without abrupt mid-thought cuts.

    """

    if not segments:

        s = max(0.0, round(peak_time - (target_duration * 0.4), 2))

        e = min(total_duration, round(s + target_duration, 2))

        return s, e



    # Find segment closest to peak_time

    peak_idx = 0

    for idx, seg in enumerate(segments):

        if seg["start"] <= peak_time <= seg["end"]:

            peak_idx = idx

            break

        if seg["start"] > peak_time:

            peak_idx = max(0, idx - 1)

            break



    # 1. Trace BACKWARD from peak_idx to find the anchor hook/sentence starter

    ideal_lead_in = min(22.0, target_duration * 0.45)

    earliest_allowed_start = max(0.0, peak_time - ideal_lead_in)

    

    best_start_idx = peak_idx

    for idx in range(peak_idx, -1, -1):

        seg = segments[idx]

        prev_seg = segments[idx - 1] if idx > 0 else None

        

        if seg["start"] >= earliest_allowed_start:

            if is_true_sentence_starter(seg, prev_seg):

                best_start_idx = idx

                if (peak_time - seg["start"]) >= 8.0:

                    break

        elif seg["start"] < earliest_allowed_start:

            if is_true_sentence_starter(seg, prev_seg):

                best_start_idx = idx

            break



    start_time = segments[best_start_idx]["start"]



    # 2. Trace FORWARD from peak_idx to find a clean, punchy sentence resolution

    best_end_idx = peak_idx

    found_clean_end = False

    

    for idx in range(peak_idx, len(segments)):

        seg = segments[idx]

        next_seg = segments[idx + 1] if idx + 1 < len(segments) else None

        current_dur = seg["end"] - start_time

        

        if current_dur > max_duration:

            break

            

        if is_clean_sentence_ender(seg, next_seg):

            best_end_idx = idx

            found_clean_end = True

            if current_dur >= (target_duration - 6.0):

                break



    end_time = segments[best_end_idx]["end"]



    # Validate duration bounds without allowing dangling endings

    if (end_time - start_time) < min_duration:

        for idx in range(best_end_idx + 1, len(segments)):

            next_seg = segments[idx + 1] if idx + 1 < len(segments) else None

            if is_clean_sentence_ender(segments[idx], next_seg) and (segments[idx]["end"] - start_time) <= max_duration:

                best_end_idx = idx

                end_time = segments[idx]["end"]

                if (end_time - start_time) >= min_duration:

                    break



        if (end_time - start_time) < min_duration:

            for idx in range(best_start_idx - 1, -1, -1):

                prev_seg = segments[idx - 1] if idx > 0 else None

                if is_true_sentence_starter(segments[idx], prev_seg):

                    start_time = segments[idx]["start"]

                    best_start_idx = idx

                    if (end_time - start_time) >= min_duration:

                        break



    start_time = max(0.0, round(start_time, 2))

    end_time = min(total_duration, round(end_time, 2))

    return start_time, end_time



def snap_to_sentence_boundaries(

    target_start: float,

    target_end: float,

    segments: List[Dict[str, Any]],

    total_duration: float,

    min_duration: float = MIN_CLIP_DURATION,

    max_duration: float = MAX_CLIP_DURATION

) -> Tuple[float, float]:

    """

    Snap candidate start/end timestamps to natural sentence beginnings and ends.

    Prevents abrupt mid-word or mid-sentence cuts in rendered clips.

    """

    if not segments:

        s = max(0.0, round(target_start, 2))

        e = min(total_duration, round(target_end, 2))

        return s, e



    num_segs = len(segments)



    # 1. Find the best sentence start near target_start that is a TRUE sentence starter

    clean_starts = []

    for idx in range(num_segs):

        seg = segments[idx]

        prev_seg = segments[idx - 1] if idx > 0 else None

        if is_true_sentence_starter(seg, prev_seg):

            dist = abs(seg["start"] - target_start)

            clean_starts.append((dist, seg["start"], idx))



    if clean_starts:
        clean_starts.sort(key=lambda x: x[0])
        best_start = clean_starts[0][1]
        best_start_idx = clean_starts[0][2]
    else:
        closest = min(range(num_segs), key=lambda i: abs(segments[i]["start"] - target_start))
        best_start = segments[closest]["start"]
        best_start_idx = closest

    # Setup Context Expansion: If start begins with a dangling connector ("Toh", "Isliye", "Aur", "But"),
    # expand backward so the setup is never cut off!
    while best_start_idx > 0:
        words = segments[best_start_idx].get("text", "").split()
        if not words:
            break
        first_w = words[0].lower().strip(".,!?;:\"'-()[]{}")
        if first_w in DANGLING_START_WORDS:
            best_start_idx -= 1
            best_start = segments[best_start_idx]["start"]
        else:
            break



    # 2. Find clean sentence ends strictly within valid duration range

    clean_ends = []

    for idx in range(best_start_idx, num_segs):

        seg = segments[idx]

        next_seg = segments[idx + 1] if idx + 1 < num_segs else None

        dur = seg["end"] - best_start

        if min_duration <= dur <= max_duration:

            if is_clean_sentence_ender(seg, next_seg):

                dist = abs(seg["end"] - target_end)

                clean_ends.append((dist, seg["end"]))



    if clean_ends:

        clean_ends.sort(key=lambda x: x[0])

        best_end = clean_ends[0][1]

    else:

        # Search slightly wider: [min_duration - 6.0, max_duration + 8.0]

        wider_ends = []

        for idx in range(best_start_idx, num_segs):

            seg = segments[idx]

            next_seg = segments[idx + 1] if idx + 1 < num_segs else None

            dur = seg["end"] - best_start

            if max(15.0, min_duration - 6.0) <= dur <= (max_duration + 8.0):

                if is_clean_sentence_ender(seg, next_seg):

                    dist = abs(seg["end"] - target_end)

                    wider_ends.append((dist, seg["end"]))

        if wider_ends:

            wider_ends.sort(key=lambda x: x[0])

            best_end = wider_ends[0][1]

        else:

            # Fallback to closest clean sentence ender after best_start

            all_clean_after = []

            for idx in range(best_start_idx, num_segs):

                seg = segments[idx]

                next_seg = segments[idx + 1] if idx + 1 < num_segs else None

                dur = seg["end"] - best_start

                if dur >= 15.0 and is_clean_sentence_ender(seg, next_seg):

                    all_clean_after.append((abs(dur - (target_end - target_start)), seg["end"]))

            if all_clean_after:

                all_clean_after.sort(key=lambda x: x[0])

                best_end = all_clean_after[0][1]

            else:

                best_end = min(total_duration, best_start + (target_end - target_start))



    best_start = max(0.0, round(best_start, 2))

    best_end = min(total_duration, round(best_end, 2))

    return best_start, best_end





# ==============================================================================

# CHANNEL 1: RELATIVE DYNAMIC AUDIO SURGE DETECTOR (THE "VIBE" CHECK)

# ==============================================================================

def detect_relative_audio_surges(

    video_or_audio_path: str,

    duration: float,

    target_duration: int = DEFAULT_CLIP_DURATION,

    top_n: int = DEFAULT_TOP_CANDIDATES

) -> List[Dict[str, Any]]:

    """

    Analyze audio with Dynamic Relative Surge Detection (Peak-to-Median dynamic range).

    Detects sudden bursts of laughter, screaming, gasps, pitch shifts, and excitement

    relative to the local background noise level (ignores steady intro/background music).

    """

    print(f"[Channel 1/3: Audio Surges] Analyzing dynamic relative excitement across {duration:.1f}s...")

    if duration <= target_duration:

        return [{"start": 0.0, "end": round(duration, 2), "audio_score": 90.0}]



    temp_dir = tempfile.mkdtemp(prefix="audio_surge_")

    wav_path = os.path.join(temp_dir, "temp_audio.wav")

    candidate_windows = []



    try:

        extracted = extract_audio_pcm(video_or_audio_path, wav_path, sample_rate=16000)

        if extracted:

            import numpy as np

            with open(wav_path, "rb") as f:

                f.seek(44)

                raw_data = f.read()

                int_samples = np.frombuffer(raw_data, dtype=np.int16)

                y = int_samples.astype(np.float32) / 32768.0

                sr = 16000



            if len(y) > sr:

                hop_length = 512

                frame_length = 2048

                num_frames = max(1, 1 + (len(y) - frame_length) // hop_length)

                shape = (num_frames, frame_length)

                strides = (y.strides[0] * hop_length, y.strides[0])

                frames = np.lib.stride_tricks.as_strided(y, shape=shape, strides=strides)

                

                # Frame-level RMS energy

                rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12)

                times = np.arange(len(rms)) * (hop_length / sr)



                # Local baseline (moving average baseline over ~20 seconds to remove steady music)

                baseline_window = max(3, int(20.0 * sr / hop_length))

                pad_size = baseline_window // 2

                padded_rms = np.pad(rms, pad_size, mode='edge')

                baseline = np.convolve(padded_rms, np.ones(baseline_window)/baseline_window, mode='valid')[:len(rms)]

                

                # Dynamic Relative Surge: Ratio of RMS to local baseline

                surge_ratio = np.maximum(0.0, rms - baseline) / (baseline + 1e-4)



                window_frames = max(1, int(target_duration * sr / hop_length))

                step_frames = max(1, int(2.0 * sr / hop_length))



                scores = []

                for i in range(0, len(rms) - window_frames + 1, step_frames):

                    w_surge = surge_ratio[i : i + window_frames]

                    w_rms = rms[i : i + window_frames]



                    start_t = float(times[i])

                    end_t = min(duration, start_t + target_duration)



                    peak_surge = float(np.max(w_surge))

                    mean_surge = float(np.mean(w_surge))

                    peak_rms = float(np.max(w_rms))



                    # Multi-factor audio metric: heavily reward relative spikes over baseline

                    audio_metric = (peak_surge * 0.5) + (mean_surge * 0.3) + (peak_rms * 0.2)

                    scores.append((start_t, end_t, audio_metric))



                if scores:

                    scores.sort(key=lambda x: x[2], reverse=True)

                    max_raw = max(s[2] for s in scores)

                    min_raw = min(s[2] for s in scores)

                    denom = (max_raw - min_raw) if (max_raw - min_raw) > 1e-6 else 1.0



                    min_separation = target_duration * 0.4

                    selected = []

                    for s_start, s_end, raw_val in scores:

                        if any(abs(s_start - exist["start"]) < min_separation for exist in selected):

                            continue

                        normalized = round(50.0 + 48.0 * ((raw_val - min_raw) / denom), 1)

                        selected.append({

                            "start": round(s_start, 2),

                            "end": round(s_end, 2),

                            "audio_score": normalized,

                            "source": "audio_surge"

                        })

                        if len(selected) >= top_n:

                            break

                    candidate_windows = selected

    except Exception as err:

        print(f"[Channel 1 Warning] Dynamic relative audio analysis error: {err}")

    finally:

        if os.path.exists(temp_dir):

            shutil.rmtree(temp_dir, ignore_errors=True)



    if not candidate_windows:

        num_splits = min(top_n, max(1, math.ceil(duration / target_duration)))

        step = (duration - target_duration) / max(1, (num_splits - 1)) if num_splits > 1 else 0

        for i in range(num_splits):

            s_time = round(i * step, 2)

            candidate_windows.append({

                "start": s_time,

                "end": round(min(duration, s_time + target_duration), 2),

                "audio_score": 75.0,

                "source": "fallback"

            })



    return candidate_windows





# ==============================================================================

# CHANNEL 2: SEMANTIC STORY & VIRAL HOOK CANDIDATE DETECTOR

# ==============================================================================

PUNCHLINE_WORDS = {

    "nothing", "done", "today", "now", "happen", "season", "truth", "you",

    "go", "start", "stop", "win", "lose", "life", "choice", "yourself",

    "it", "get", "live", "make", "die", "time", "succeed", "fail", "real"

}



def score_transcript_hook_and_story(

    text_slice: str,

    opener_slice: str,

    word_count: int,

    duration: float

) -> Tuple[float, str]:

    """

    Score semantic virality, curiosity hooks, narrative completeness, and pacing of a transcript slice.

    100% open-source heuristic model (no paid API calls required).

    Returns (hook_score_100, candidate_title).

    """

    if not text_slice or word_count < 4:

        return 50.0, "Interesting Moment"



    lower_text = text_slice.lower()

    lower_opener = opener_slice.lower()

    first_words = lower_opener.split()[:5]



    score = 60.0  # Clean baseline score



    # 1. First 3-5 Seconds Hook Strength (The Scroll-Stopper):

    # Questions & curiosity hooks

    if any(q in first_words for q in HOOK_QUESTION_WORDS) or "?" in opener_slice:

        score += 16.0

    # Second-person address ('you', 'your') - hooks audience directly

    if any(w in {"you", "your", "you're", "we", "everybody"} for w in first_words):

        score += 8.0

    # Numerical or list hook ('3 reasons', 'one thing', 'first step')

    if re.search(r'\b(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:reasons?|things?|steps?|ways?|mistakes?|secrets?)\b', lower_opener):

        score += 14.0



    # 2. Viral Trigger Regex Matches (Curiosity gap, controversy, superlatives, shocking words)

    trigger_matches = 0

    for pattern in HOOK_TRIGGERS:

        if re.search(pattern, lower_text, re.IGNORECASE):

            trigger_matches += 1

    score += min(18.0, trigger_matches * 5.0)



    # 3. Conversational Pacing & Energy (Words Per Minute):

    # Ideal viral short pacing is 125 - 175 WPM

    wpm = (word_count / max(5.0, duration)) * 60.0

    if 125 <= wpm <= 175:

        score += 10.0

    elif 100 <= wpm < 125 or 175 < wpm <= 200:

        score += 5.0

    elif wpm < 80:

        score -= 8.0  # Boring silence / dragging speech



    # 4. Narrative Completeness & Structural Coherence:

    clean_strip = text_slice.strip()

    # Bonus for clean sentence beginning

    if clean_strip and clean_strip[0].isupper() and clean_strip.split()[0].lower() not in DANGLING_START_WORDS:

        score += 6.0

    # Bonus for clean terminal punctuation

    if clean_strip and clean_strip[-1] in {".", "!", "?"}:

        score += 8.0

    

    # 5. Climax & Punchline Resolution (Ends on an emphatic resolution)

    words = clean_strip.split()

    if words:

        last_clean = words[-1].lower().strip(".,!?;:\"'")

        if last_clean in PUNCHLINE_WORDS:

            score += 16.0

        elif last_clean in DANGLING_END_WORDS or last_clean in DANGLING_START_WORDS:

            score -= 22.0



    score = max(40.0, min(100.0, score))



    # Generate Smart Title from first sentence or strong topic clause

    clean_title = generate_smart_title_from_text(text_slice)



    return round(score, 1), clean_title





def generate_smart_title_from_text(text: str) -> str:

    """Generate a clean, viral 3-6 word title from transcript text."""

    if not text:

        return "Top Video Moment"



    # Normalize unicode to clean ASCII (converts accented characters like \u1edb to normal Latin)

    clean = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')

    clean = re.sub(r'\[.*?\]', '', clean).strip()

    sentences = re.split(r'[.!?\n]', clean)

    first_sentence = sentences[0].strip() if sentences else clean

    

    words = [w.strip() for w in first_sentence.split() if w.strip()]

    if 3 <= len(words) <= 7:

        title = " ".join(words).capitalize()

        return title.rstrip(",.;:-")



    if len(words) > 7:

        title = " ".join(words[:5]).capitalize() + "..."

        return title



    return "Best Video Highlight"





def detect_semantic_story_candidates(

    segments: List[Dict[str, Any]],

    duration: float,

    target_duration: int = DEFAULT_CLIP_DURATION,

    top_n: int = DEFAULT_TOP_CANDIDATES

) -> List[Dict[str, Any]]:

    """

    Scan transcript across sentence boundaries to find high-converting story blocks.

    Identifies setups, punchlines, controversial debates, and curiosity hooks.

    """

    print(f"[Channel 2/3: Semantic Stories] Scanning {len(segments)} speech segments for viral story hooks...")
    if not segments:
        return []

    # Priority 1: Sentence-ID Driven LLM Narrative Arc Finder (AI Finder, not Regex)
    try:
        from transcript_arc_finder import discover_story_arcs_with_sentence_ids
        arc_moments = discover_story_arcs_with_sentence_ids(
            segments=segments,
            target_moments=top_n,
            min_duration=MIN_CLIP_DURATION,
            max_duration=MAX_CLIP_DURATION
        )
        if arc_moments and len(arc_moments) >= 1:
            print(f"[Channel 2/3: Semantic Stories] LLM Arc Finder discovered {len(arc_moments)} complete story arcs!")
            ai_candidates = []
            for arc in arc_moments:
                ai_candidates.append({
                    "start": arc["start"],
                    "end": arc["end"],
                    "duration": arc["duration"],
                    "score": float(arc.get("virality_score", 95)),
                    "semantic_score": float(arc.get("virality_score", 95)),
                    "title": arc.get("title") or "Viral Story Arc 🎯",
                    "hook_quote": arc.get("hook_quote", ""),
                    "reason": arc.get("virality_reason", "Complete story arc from setup to payoff."),
                    "source": "llm_sentence_arc_finder"
                })
            return ai_candidates
    except Exception as arc_err:
        print(f"[Channel 2/3: Semantic Stories] Arc finder notice: {arc_err}. Falling back to sliding window heuristic.")

    candidates = []
    num_segs = len(segments)



    for i in range(num_segs):

        start_seg = segments[i]

        prev_seg = segments[i - 1] if i > 0 else None

        if not is_true_sentence_starter(start_seg, prev_seg):

            continue

        c_start = start_seg["start"]

        

        # Scan forward for complete, grammatically resolved story endings

        candidate_arcs = []

        for j in range(i, num_segs):

            seg = segments[j]

            next_seg = segments[j + 1] if j + 1 < num_segs else None

            curr_dur = seg["end"] - c_start

            

            if curr_dur > MAX_CLIP_DURATION:

                break

                

            if curr_dur >= MIN_CLIP_DURATION:

                if is_clean_sentence_ender(seg, next_seg):

                    accum_segs = segments[i:j+1]

                    full_text = " ".join([s["text"] for s in accum_segs]).strip()

                    opener_text = " ".join([s["text"] for s in accum_segs[:2]]).strip()

                    words = full_text.split()

                    

                    hook_score, title = score_transcript_hook_and_story(

                        text_slice=full_text,

                        opener_slice=opener_text,

                        word_count=len(words),

                        duration=curr_dur

                    )

                    

                    # Preference for target_duration sweet spot (between 22s and 60s)

                    dur_bonus = 5.0 if 22.0 <= curr_dur <= 60.0 else 0.0

                    candidate_arcs.append({

                        "start": round(c_start, 2),

                        "end": round(seg["end"], 2),

                        "semantic_score": round(hook_score + dur_bonus, 1),

                        "title": title,

                        "text": full_text,

                        "duration": round(curr_dur, 2),

                        "source": "semantic_story"

                    })



        if candidate_arcs:

            candidate_arcs.sort(key=lambda x: x["semantic_score"], reverse=True)

            candidates.append(candidate_arcs[0])



    # Sort candidates by semantic score and apply strict Non-Maximum Suppression

    candidates.sort(key=lambda x: x["semantic_score"], reverse=True)

    selected = []

    for cand in candidates:

        cand_s, cand_e = cand["start"], cand["end"]

        has_overlap = False

        for s in selected:

            inter = max(0.0, min(cand_e, s["end"]) - max(cand_s, s["start"]))

            if inter > 1.0:

                has_overlap = True

                break

        if has_overlap:

            continue

        selected.append(cand)

        if len(selected) >= top_n:

            break



    return selected





# ==============================================================================

# CHANNEL 3: YOUTUBE COMMENT TIMESTAMP EXTRACTION (SOCIAL PROOF)

# ==============================================================================

def parse_timestamp_string(ts_str: str) -> Optional[float]:

    """Parse timestamp strings like '2:34', '1:05:20', '5m12s', '45s' into seconds."""

    ts_str = ts_str.strip().lower()

    

    colon_match = re.match(r'^(?:(\d{1,2}):)?([0-5]?\d):([0-5]\d)$', ts_str)

    if colon_match:

        hours = int(colon_match.group(1)) if colon_match.group(1) else 0

        minutes = int(colon_match.group(2))

        seconds = int(colon_match.group(3))

        return float(hours * 3600 + minutes * 60 + seconds)

    

    min_sec_match = re.match(r'^(\d+)\s*(?:m|min|mins|minute|minutes)\s*(?:(\d+)\s*(?:s|sec|secs|second|seconds))?$', ts_str)

    if min_sec_match:

        minutes = int(min_sec_match.group(1))

        seconds = int(min_sec_match.group(2)) if min_sec_match.group(2) else 0

        return float(minutes * 60 + seconds)



    sec_match = re.match(r'^(\d+)\s*(?:s|sec|secs|second|seconds)$', ts_str)

    if sec_match:

        return float(int(sec_match.group(1)))



    return None





def extract_youtube_comment_timestamps(youtube_url: str, max_comments: int = 100) -> List[float]:

    """Fetch top YouTube comments and extract all timestamp references."""

    print(f"[Channel 3/3: Comments] Mining timestamps from top {max_comments} YouTube comments...")

    timestamps: List[float] = []

    

    ts_regex = re.compile(

        r'(?:\b(?:\d{1,2}:)?[0-5]?\d:[0-5]\d\b)|'

        r'(?:\b\d+\s*(?:m|min|mins|minute|minutes)\s*(?:\d+\s*(?:s|sec|secs|second|seconds))?\b)|'

        r'(?:\b\d+\s*(?:s|sec|secs|second|seconds)\b)',

        re.IGNORECASE

    )



    try:

        import yt_dlp

        ydl_opts = {

            'get_comments': True,

            'extractor_args': {

                'youtube': {

                    'max_comments': [str(max_comments), 'all', str(max_comments), '0'],

                    'player_client': ['android_vr', 'web', 'mweb']

                }

            },

            'skip_download': True,

            'quiet': True,

            'no_warnings': True,

            'nocheckcertificate': True,

            'extract_flat': False,

        }



        cookie_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
        if os.path.exists(cookie_path):
            ydl_opts['cookiefile'] = cookie_path
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:

            info = ydl.extract_info(youtube_url, download=False)

            comments = info.get('comments', []) if info else []

            for c in comments:

                text = c.get('text', '') or ''

                matches = ts_regex.findall(text)

                for m in matches:

                    ts = parse_timestamp_string(m)

                    if ts is not None and ts >= 0:

                        timestamps.append(ts)



    except Exception as e:

        print(f"[Channel 3 Notice] Could not fetch comments from YouTube ({e}). Proceeding without social proof.")



    print(f"  -> Extracted {len(timestamps)} comment timestamps: {sorted(timestamps)}")

    return timestamps





def boost_candidates_with_comments(

    candidates: List[Dict[str, Any]],

    comment_timestamps: List[float],

    tolerance_seconds: float = 6.0

) -> List[Dict[str, Any]]:

    """Match comment timestamps against candidate windows to add social proof scores."""

    has_comments = len(comment_timestamps) > 0

    updated = []



    for cand in candidates:

        start = cand["start"]

        end = cand["end"]

        

        mentions = sum(

            1 for ts in comment_timestamps

            if (start - tolerance_seconds) <= ts <= (end + tolerance_seconds)

        )

        

        c_copy = dict(cand)

        c_copy["comment_mentions"] = mentions

        if has_comments:

            c_copy["comment_score"] = min(100.0, mentions * 35.0) if mentions > 0 else 0.0

        else:

            c_copy["comment_score"] = None

        updated.append(c_copy)



    return updated





# ==============================================================================

# LLM EVALUATION (OPENAI / GEMINI COMPATIBILITY)

# ==============================================================================

_CACHED_GROQ_CLIENT = None



def get_cached_groq_client():

    """Module-level cached Groq client singleton for fast repeated cloud inference."""

    global _CACHED_GROQ_CLIENT

    if _CACHED_GROQ_CLIENT is None:

        key = os.getenv("GROQ_API_KEY")

        if key and key.strip().startswith("gsk_"):

            try:

                from groq import Groq

                _CACHED_GROQ_CLIENT = Groq(api_key=key.strip())

                print("  -> Initialized Groq Cloud Client (Qwen 3.8 27B) for Hindi/Hinglish/English AI rating.")

            except Exception as e:

                print(f"[Groq Warning] Could not initialize Groq client: {e}")

                _CACHED_GROQ_CLIENT = False

        else:

            _CACHED_GROQ_CLIENT = False

    return _CACHED_GROQ_CLIENT if _CACHED_GROQ_CLIENT is not False else None





def evaluate_context_with_llm(text: str, duration: float, opening_text: Optional[str] = None) -> Tuple[float, str]:

    """

    Pass candidate transcript to Groq Cloud LLM for viral hook rating (1-10) and title.

    Specially tuned for Hindi, Hinglish, and English conversational nuances.

    100% Free cloud inference with zero local GPU/CPU load.

    """

    if not text or len(text.split()) < 3:

        return 7.0, "Engaging Video Highlight"



    words = text.split()

    hook_slice = opening_text if opening_text else " ".join(words[:10])



    prompt = (
        f"You are an expert viral short-form video editor specializing in YouTube Shorts and Instagram Reels.\n\n"
        f"Opening Hook Zone (First 3-5s of speech):\n"
        f"\"\"\"{hook_slice}\"\"\"\n\n"
        f"Full Speech Segment Transcript (~{int(duration)}s):\n"
        f"\"\"\"{text}\"\"\"\n\n"
        f"Instructions:\n"
        f"1. Rate viral potential on a scale of 1-10:\n"
        f"   - Crucial: Does the opening hook ('{hook_slice}') instantly grab the viewer (curiosity gap, provocative statement, question, bold claim) without feeling cut mid-sentence?\n"
        f"   - Does it deliver a satisfying revelation, emotional punch, or insight before ending?\n"
        f"   - Is it completely coherent as a standalone clip?\n"
        f"2. Generate an ultra-catchy, viral 3-6 word title summarizing this exact moment's hook/core insight (DO NOT use generic titles like 'Interesting Moment' or 'Video Highlight').\n\n"
        f"Respond with JSON ONLY in this format:\n"
        f"{{\"rating\": 8.8, \"title\": \"Punchy 3-6 Word Title\"}}"
    )

    # 1. Try Gemini 3.8 / 3.5 / Flash-Latest first
    from transcript_arc_finder import get_gemini_client
    g_client = get_gemini_client()
    if g_client:
        for m_name in ["gemini-3.8-flash", "gemini-3.5-flash", "gemini-flash-latest"]:
            try:
                g_res = g_client.models.generate_content(
                    model=m_name,
                    contents=prompt,
                    config={
                        "response_mime_type": "application/json",
                        "temperature": 0.3
                    }
                )
                if g_res and g_res.text:
                    data = json.loads(g_res.text.strip())
                    rating = max(1.0, min(10.0, float(data.get("rating", 8.0))))
                    raw_title = data.get("title", "").strip()
                    title = raw_title if raw_title and len(raw_title) > 3 else generate_smart_title_from_text(text)
                    return rating, title
            except Exception:
                continue

    # 2. Try Groq Cloud LLM (Qwen 3.8 27B) as backup
    client = get_cached_groq_client()
    if client:
        try:
            resp = client.chat.completions.create(
                model="qwen/qwen3.8-27b",
                messages=[
                    {"role": "system", "content": "You are an expert viral short video curator. Always reply in valid JSON only."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.3,
                max_tokens=150,
                response_format={"type": "json_object"}
            )
            raw_content = resp.choices[0].message.content or "{}"
            data = json.loads(raw_content)
            rating = max(1.0, min(10.0, float(data.get("rating", 7.5))))
            raw_title = data.get("title", "").strip()
            title = raw_title if raw_title and len(raw_title) > 3 else generate_smart_title_from_text(text)
            return rating, title
        except Exception as err:
            print(f"  -> Groq LLM evaluation notice: {err}. Gracefully falling back to local heuristic.")



    # 2. Local heuristic fallback

    words = text.split()

    hook_score, smart_title = score_transcript_hook_and_story(

        text_slice=text,

        opener_slice=" ".join(words[:5]),

        word_count=len(words),

        duration=duration

    )

    rating_1_to_10 = round(hook_score / 10.0, 1)

    return rating_1_to_10, smart_title





# ==============================================================================

# MAIN SMART BEST MOMENT DETECTOR 2.0 ENTRYPOINT

# ==============================================================================

def detect_best_moments(

    video_path: str,

    youtube_url: Optional[str] = None,

    duration: Optional[float] = None,

    target_duration: int = DEFAULT_CLIP_DURATION,

    top_k: int = FINAL_TOP_MOMENTS,

    ai_enabled: bool = False,

    progress_callback: Optional[Callable[[str, int, str], None]] = None

) -> List[Dict[str, Any]]:

    """

    Industry-grade Best Moment Detector 2.0:

    1. Transcribes full speech with faster-whisper to get precise phrase timestamps.

    2. Runs Dual-Channel Candidate Generation (Semantic Story Hooks + Acoustic Relative Energy Surges).

    3. Mines YouTube comment timestamps for community social proof.

    4. Snaps all candidate cuts to sentence/silence boundaries (0 mid-sentence cuts).

    5. Evaluates Multi-Factor Viral Scoring and outputs top K moments.

    """

    if duration is None or duration <= 0:

        from pipeline import get_video_duration

        duration = get_video_duration(video_path)



    print(f"\n=======================================================")

    print(f"[Smart Moment Detector 2.0] Analyzing Video: {video_path} ({duration:.1f}s)")

    print(f"=======================================================")



    if duration <= target_duration:

        title = generate_smart_title_from_text(os.path.splitext(os.path.basename(video_path))[0])

        return [{
            "start": 0.0,
            "end": round(duration, 2),
            "title": title,
            "score": 95
        }]

    # --------------------------------------------------------------------------
    # MOMENT ENGINE V3 (AI mode with MOMENT_ENGINE=v3): same engine as the moments list
    # --------------------------------------------------------------------------
    if ai_enabled and os.getenv("MOMENT_ENGINE", "v2").strip().lower() == "v3":
        try:
            from moments_v3 import discover_moments_v3
            if progress_callback:
                progress_callback("discovering_moments", 45, "Reading the dialogue and reactions to find the best moments...")
            is_url = bool(youtube_url) and youtube_url.startswith("http")
            v3_res = discover_moments_v3(
                video_source=youtube_url if is_url else video_path,
                target_duration=target_duration,
                max_moments=top_k,
                known_duration=duration,
                local_path=video_path if is_url else None,
                exact_count=True,
            )
            v3_moments = [m for m in v3_res.get("moments", []) if m["end"] <= duration + 1.0]
            if v3_moments:
                return [{
                    "start": m["start"], "end": m["end"], "duration": m["duration"], "title": m["title"],
                    "score": m["score"], "virality_reason": m["reason"], "hook_quote": m["hook_quote"],
                } for m in v3_moments[:top_k]]
        except Exception as v3_err:
            print(f"[MomentsV3] direct generate falling back to the old detectors: {v3_err}", flush=True)

    # --------------------------------------------------------------------------
    # STAGE 0: GAMING MULTIMODAL VIRAL ENGINE (If AI Enabled)
    # --------------------------------------------------------------------------
    if ai_enabled:
        try:
            from gaming_moments_engine import discover_gaming_viral_moments
            # Prefer the already-downloaded local file so the engine can actually
            # listen (audio tension) and watch (gameplay/facecam motion).
            # The YouTube URL is passed separately, only for the heatmap.
            has_local_file = bool(video_path) and os.path.isfile(video_path)
            source_for_gaming = video_path if has_local_file else youtube_url
            if source_for_gaming:
                if progress_callback:
                    progress_callback("discovering_gaming_peaks", 45, "Multimodal Gaming Engine analyzing clutches, reactions & heatmaps...")
                gaming_res = discover_gaming_viral_moments(
                    video_source=source_for_gaming,
                    target_duration=target_duration,
                    max_moments=top_k,
                    known_duration=duration,
                    youtube_url=youtube_url
                )
                g_moments = gaming_res.get("moments", [])
                anchor_count = int(gaming_res.get("signal_anchor_count", 0) or 0)
                if anchor_count == 0:
                    # No real signal (no heatmap, no audio/visual peaks): the engine only
                    # produced evenly spaced guesses. Use the transcript pipeline instead.
                    print("[Smart Moment Detector 2.0] Gaming engine found no real signal anchors. Falling back to transcript + audio pipeline.")
                    g_moments = []
                if g_moments and len(g_moments) >= 1:
                    print(f"[Smart Moment Detector 2.0] Successfully generated {len(g_moments)} multimodal gaming moments!")
                    formatted = []
                    for m in g_moments[:top_k]:
                        formatted.append({
                            "start": float(m.get("start", 0.0)),
                            "end": float(m.get("end", target_duration)),
                            "duration": float(m.get("duration", m.get("end", 0.0) - m.get("start", 0.0))),
                            "title": m.get("title") or "Viral Gaming Moment 🎯",
                            "score": int(m.get("virality_score", 95)),
                            "virality_reason": m.get("virality_reason", ""),
                            "hook_quote": m.get("hook_quote", ""),
                        })
                    return formatted
        except Exception as g_err:
            print(f"[Smart Moment Detector 2.0] Gaming multimodal notice: {g_err}. Falling back to standard pipeline.")

    # --------------------------------------------------------------------------
    # STAGE 1: SPEECH TRANSCRIPTION & PHRASE TIMESTAMPS
    # --------------------------------------------------------------------------

    if progress_callback:

        progress_callback("analyzing_transcript", 40, "Stage 1/3: Transcribing audio & mapping sentence boundaries...")



    transcript_segments = transcribe_video_audio(video_path)



    # --------------------------------------------------------------------------

    # STAGE 2: DUAL-CHANNEL CANDIDATE PROPOSALS

    # --------------------------------------------------------------------------

    if progress_callback:

        progress_callback("analyzing_audio", 55, "Stage 2/3: Scanning dynamic relative audio surges & semantic story hooks...")



    # Channel A: Semantic Story Blocks

    semantic_candidates = detect_semantic_story_candidates(

        segments=transcript_segments,

        duration=duration,

        target_duration=target_duration,

        top_n=8

    )



    # Channel B: Dynamic Relative Audio Surges (Laughter, excitement, shouts vs background)

    audio_candidates = detect_relative_audio_surges(

        video_or_audio_path=video_path,

        duration=duration,

        target_duration=target_duration,

        top_n=8

    )



    # Channel C: Social Proof Comments

    if progress_callback:

        progress_callback("analyzing_comments", 65, "Stage 3/4: Mining community comment timestamps...")



    comment_timestamps = []

    if youtube_url and ("youtube.com" in youtube_url or "youtu.be" in youtube_url):

        comment_timestamps = extract_youtube_comment_timestamps(youtube_url, max_comments=100)



    # Channel D: YouTube "Most Replayed" Heatmap (Route 2 Audience Signal)

    if progress_callback:

        progress_callback("analyzing_heatmap", 75, "Stage 4/4: Extracting YouTube 'Most Replayed' heatmap curve...")



    heatmap_markers = []

    has_heatmap = False

    if youtube_url and ("youtube.com" in youtube_url or "youtu.be" in youtube_url):

        try:

            hm_data = extract_heatmap(youtube_url)

            if hm_data.get("has_heatmap"):

                heatmap_markers = hm_data.get("markers", [])

                has_heatmap = len(heatmap_markers) > 0

                if has_heatmap:

                    print(f"[Channel 4: Heatmap] Successfully extracted {len(heatmap_markers)} viewer replay segments!")

        except Exception as e:

            print(f"[Channel 4 Notice] Could not extract heatmap: {e}. Gracefully falling back.")



    # Channel E: Visual Dynamics & Face Motion (Vision-AI)

    visual_timeline = None

    try:

        if progress_callback:

            progress_callback("analyzing_visual", 80, "Stage 5/6: Scanning visual motion energy & face dynamics...")

        visual_analyzer = VisualDynamicsAnalyzer(sample_fps=2.0)

        visual_timeline = visual_analyzer.analyze_video(video_path)

        print(f"[Channel 5: Vision-AI] Extracted {len(visual_timeline.get('timeline', []))} timeline frames for visual motion analysis.")

    except Exception as e:

        print(f"[Channel 5 Notice] Visual dynamics analysis failed: {e}. Gracefully falling back.")

        visual_timeline = None



    # Channel F: Prosodic Intonation, Pitch (F0) Modulation & Whisper Hooks (Phase 2)

    prosody_analyzer = ProsodyDynamicsAnalyzer()

    prosody_data = None

    temp_prosody_wav = None

    try:

        if progress_callback:

            progress_callback("analyzing_prosody", 85, "Stage 6/6: Scanning vocal prosody, pitch modulation & whisper hooks...")

        temp_prosody_wav = os.path.join(tempfile.gettempdir(), f"prosody_{os.getpid()}_{int(duration)}.wav")

        if extract_audio_pcm(video_path, temp_prosody_wav):

            prosody_data = prosody_analyzer.analyze_audio_file(temp_prosody_wav)

            print(f"[Channel 6: Prosody-AI] Extracted {len(prosody_data.get('timeline', []))} frames for pitch & vocal modulation.")

    except Exception as e:

        print(f"[Channel 6 Notice] Prosody analysis failed: {e}. Gracefully falling back.")

        prosody_data = None



    # --------------------------------------------------------------------------

    # UNIFIED CANDIDATE POOL & SENTENCE BOUNDARY SNAPPING

    # --------------------------------------------------------------------------

    raw_pool = []

    

    for sc in semantic_candidates:

        raw_pool.append({

            "start": sc["start"],

            "end": sc["end"],

            "semantic_score": sc["semantic_score"],

            "audio_score": 70.0,

            "title": sc["title"],

            "text": sc.get("text", "")

        })



    for ac in audio_candidates:

        t_slice = ""

        if transcript_segments:

            t_slice = " ".join([

                s["text"] for s in transcript_segments

                if not (s["end"] < ac["start"] or s["start"] > ac["end"])

            ]).strip()

        

        hook_sc, title = score_transcript_hook_and_story(

            text_slice=t_slice,

            opener_slice=" ".join(t_slice.split()[:4]),

            word_count=len(t_slice.split()),

            duration=ac["end"] - ac["start"]

        )



        raw_pool.append({

            "start": ac["start"],

            "end": ac["end"],

            "semantic_score": hook_sc,

            "audio_score": ac["audio_score"],

            "title": title,

            "text": t_slice

        })



    # Seed candidates from Heatmap peaks using Backward Narrative Tracing

    if has_heatmap:

        hm_seed_clips = generate_clip_windows(

            heatmap_markers,

            target_clip_duration=float(target_duration),

            min_intensity_threshold=0.45,

            max_clips=6

        )

        for hmc in hm_seed_clips:

            peak_time = hmc["peak_second"]

            if transcript_segments:

                s_time, e_time = trace_narrative_context_for_peak(

                    peak_time=peak_time,

                    segments=transcript_segments,

                    total_duration=duration,

                    target_duration=float(target_duration),

                    min_duration=MIN_CLIP_DURATION,

                    max_duration=MAX_CLIP_DURATION

                )

            else:

                s_time = hmc["start_seconds"]

                e_time = min(duration, hmc["end_seconds"])



            t_slice = ""

            if transcript_segments:

                t_slice = " ".join([

                    s["text"] for s in transcript_segments

                    if not (s["end"] < s_time or s["start"] > e_time)

                ]).strip()



            hook_sc, title = score_transcript_hook_and_story(

                text_slice=t_slice,

                opener_slice=" ".join(t_slice.split()[:5]),

                word_count=len(t_slice.split()),

                duration=e_time - s_time

            )



            raw_pool.append({

                "start": s_time,

                "end": e_time,

                "semantic_score": hook_sc,

                "audio_score": 75.0,

                "heatmap_score": hmc["window_score"],

                "title": title,

                "text": t_slice,

                "source": "heatmap_surge"

            })



    boosted_pool = boost_candidates_with_comments(raw_pool, comment_timestamps, tolerance_seconds=6.0)



    snapped_candidates = []

    for cand in boosted_pool:

        snapped_s, snapped_e = snap_to_sentence_boundaries(

            target_start=cand["start"],

            target_end=cand["end"],

            segments=transcript_segments,

            total_duration=duration,

            min_duration=MIN_CLIP_DURATION,

            max_duration=MAX_CLIP_DURATION

        )



        cand_copy = dict(cand)

        cand_copy["start"] = snapped_s

        cand_copy["end"] = snapped_e

        cand_copy["duration"] = round(snapped_e - snapped_s, 2)



        # Refresh text and hook score on the final snapped boundaries

        if transcript_segments:

            cand_segs = [

                s["text"] for s in transcript_segments

                if not (s["end"] < snapped_s or s["start"] > snapped_e)

            ]

            final_text = " ".join(cand_segs).strip()

            if final_text:

                cand_copy["text"] = final_text

                opener = cand_segs[0] if cand_segs else " ".join(final_text.split()[:10])

                if ai_enabled:

                    llm_rating, llm_title = evaluate_context_with_llm(

                        text=final_text,

                        duration=cand_copy["duration"],

                        opening_text=opener

                    )

                    cand_copy["semantic_score"] = round(llm_rating * 10.0, 1)

                    cand_copy["title"] = llm_title

                else:

                    # Pure Heuristic Mode: 0 API cost, zero cloud latency

                    h_score, h_title = score_transcript_hook_and_story(

                        text_slice=final_text,

                        opener_slice=opener,

                        word_count=len(final_text.split()),

                        duration=cand_copy["duration"]

                    )

                    cand_copy["semantic_score"] = h_score

                    cand_copy["title"] = h_title



        snapped_candidates.append(cand_copy)



    # --------------------------------------------------------------------------

    # MULTI-FACTOR FINAL VIRAL SCORING

    # --------------------------------------------------------------------------

    has_comments = len(comment_timestamps) > 0

    scored_candidates = []



    for cand in snapped_candidates:

        s_score = cand.get("semantic_score", 70.0)

        a_score = cand.get("audio_score", 70.0)

        c_score = cand.get("comment_score")

        

        # Calculate Heatmap score for the actual snapped window

        if has_heatmap:

            hm_score = get_window_intensity_score(heatmap_markers, cand["start"], cand["end"])

            cand["heatmap_score"] = hm_score

        else:

            cand["heatmap_score"] = None

        

        word_count = len(cand.get("text", "").split())

        wpm = (word_count / max(5.0, cand["duration"])) * 60.0

        pacing_score = 80.0

        if 125 <= wpm <= 175:

            pacing_score = 95.0

        elif wpm < 80:

            pacing_score = 60.0



        # Visual Dynamics Scoring (Vision-AI)

        v_score = 65.0

        v_hook_score = 65.0

        has_visual = visual_timeline is not None

        if has_visual:

            try:

                v_metrics = visual_analyzer.score_window(visual_timeline, cand["start"], cand["end"])

                v_score = v_metrics.get("visual_overall", 65.0)

                v_hook_score = v_metrics.get("visual_hook", 65.0)

                cand["visual_score"] = v_score

                cand["visual_hook"] = v_hook_score

                cand["face_score"] = v_metrics.get("face_score", 50.0)

            except Exception:

                has_visual = False



        # Prosodic & Pitch Dynamics Scoring (Prosody-AI Phase 2)

        p_overall = 75.0

        p_hook = 75.0

        has_prosody = prosody_data is not None

        if has_prosody:

            try:

                p_metrics = prosody_analyzer.score_window(prosody_data, cand["start"], cand["end"])

                p_overall = p_metrics.get("prosody_overall", 75.0)

                p_hook = p_metrics.get("prosody_hook", 75.0)

                cand["prosody_score"] = p_overall

                cand["prosody_hook"] = p_hook

                cand["pitch_variance"] = p_metrics.get("pitch_variance_score", 75.0)

                cand["whisper_score"] = p_metrics.get("whisper_score", 50.0)

            except Exception:

                has_prosody = False



        # Multi-factor score computation with Vision-AI + Prosody-AI integration

        if has_visual and has_prosody:

            if has_heatmap:

                hm_sc = cand.get("heatmap_score", 50.0)

                final_score = (

                    (s_score * 0.45) +

                    (v_hook_score * 0.12) +

                    (v_score * 0.08) +

                    (p_hook * 0.10) +

                    (p_overall * 0.05) +

                    (hm_sc * 0.12) +

                    (a_score * 0.05) +

                    (pacing_score * 0.03)

                )

            elif has_comments and c_score is not None:

                final_score = (

                    (s_score * 0.48) +

                    (v_hook_score * 0.12) +

                    (v_score * 0.08) +

                    (p_hook * 0.12) +

                    (p_overall * 0.06) +

                    (a_score * 0.06) +

                    (c_score * 0.05) +

                    (pacing_score * 0.03)

                )

            else:

                final_score = (

                    (s_score * 0.50) +

                    (v_hook_score * 0.14) +

                    (v_score * 0.08) +

                    (p_hook * 0.12) +

                    (p_overall * 0.06) +

                    (a_score * 0.06) +

                    (pacing_score * 0.04)

                )

        elif has_visual:

            if has_heatmap:

                hm_sc = cand.get("heatmap_score", 50.0)

                final_score = (

                    (s_score * 0.50) +

                    (v_hook_score * 0.12) +

                    (v_score * 0.08) +

                    (hm_sc * 0.15) +

                    (a_score * 0.10) +

                    (pacing_score * 0.05)

                )

            elif has_comments and c_score is not None:

                final_score = (

                    (s_score * 0.55) +

                    (v_hook_score * 0.12) +

                    (v_score * 0.08) +

                    (a_score * 0.12) +

                    (c_score * 0.08) +

                    (pacing_score * 0.05)

                )

            else:

                final_score = (

                    (s_score * 0.60) +

                    (v_hook_score * 0.14) +

                    (v_score * 0.08) +

                    (a_score * 0.12) +

                    (pacing_score * 0.06)

                )

        else:

            if has_heatmap:

                hm_sc = cand.get("heatmap_score", 50.0)

                if has_comments and c_score is not None:

                    final_score = (

                        (s_score * 0.60) +

                        (hm_sc * 0.20) +

                        (a_score * 0.10) +

                        (c_score * 0.05) +

                        (pacing_score * 0.05)

                    )

                else:

                    final_score = (

                        (s_score * 0.65) +

                        (hm_sc * 0.20) +

                        (a_score * 0.10) +

                        (pacing_score * 0.05)

                    )

            elif has_comments and c_score is not None:

                final_score = (

                    (s_score * 0.65) +

                    (a_score * 0.15) +

                    (c_score * 0.15) +

                    (pacing_score * 0.05)

                )

            else:

                final_score = (

                    (s_score * 0.75) +

                    (a_score * 0.15) +

                    (pacing_score * 0.10)

                )



        cand["score"] = int(round(max(40.0, min(99.0, final_score))))

        scored_candidates.append(cand)



    # --------------------------------------------------------------------------

    # NON-MAXIMUM SUPPRESSION & TOP K MOMENTS SELECTION

    # --------------------------------------------------------------------------

    scored_candidates.sort(key=lambda x: x["score"], reverse=True)

    

    final_moments = []

    min_separation = target_duration * 0.45

    

    for cand in scored_candidates:

        cand_s, cand_e = cand["start"], cand["end"]

        # Strictly reject candidate if it overlaps more than 1.0s with any already selected moment

        has_overlap = False

        for exist in final_moments:

            ex_s, ex_e = exist["start"], exist["end"]

            overlap = max(0.0, min(cand_e, ex_e) - max(cand_s, ex_s))

            if overlap > 1.0:

                has_overlap = True

                break

        if has_overlap:

            continue

        

        moment_dict = {

            "start": cand["start"],

            "end": cand["end"],

            "title": cand["title"],

            "score": cand["score"]

        }

        if cand.get("heatmap_score") is not None:

            moment_dict["heatmap_score"] = cand["heatmap_score"]

        if cand.get("visual_score") is not None:

            moment_dict["visual_score"] = cand["visual_score"]

            moment_dict["visual_hook"] = cand.get("visual_hook")

            moment_dict["face_score"] = cand.get("face_score")

        if cand.get("prosody_score") is not None:

            moment_dict["prosody_score"] = cand["prosody_score"]

            moment_dict["prosody_hook"] = cand.get("prosody_hook")

            moment_dict["pitch_variance"] = cand.get("pitch_variance")

            moment_dict["whisper_score"] = cand.get("whisper_score")

        final_moments.append(moment_dict)



        if len(final_moments) >= top_k:

            break



    if not final_moments:

        final_moments = [{

            "start": 0.0,

            "end": round(min(duration, float(target_duration)), 2),

            "title": "Top Moment Highlight",

            "score": 85

        }]



    if temp_prosody_wav and os.path.exists(temp_prosody_wav):

        try:

            os.remove(temp_prosody_wav)

        except Exception:

            pass



    print(f"[Smart Moment Detector 2.0] Selected Top {len(final_moments)} Moments:")

    print(json.dumps(final_moments, indent=2))

    return final_moments





if __name__ == "__main__":

    import sys

    print("Testing Smart Best Moment Detector 2.0...")

    if len(sys.argv) > 1:

        test_video = sys.argv[1]

        url = sys.argv[2] if len(sys.argv) > 2 else None

        res = detect_best_moments(test_video, url)

        print("Detected Moments:", res)

    else:

        print("Usage: python moment_detector.py <video_file> [youtube_url]")

