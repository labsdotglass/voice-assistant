"""Backchannels: the short sounds you make to show you're listening ("mm-hm", "okay", "yeah", "right").

Said while voice speaks, they aren't an interruption: voice keeps talking and the words go nowhere (#67).
Anything else you say over it is (BargeInGate's KeepTalkingStart, in helper_transport.py).

A text is a backchannel when every word of it, repeats included ("okay okay"), is one of these, in any
language: Whisper often writes "okay" or "mm-hm" in English whatever language you speak, and a word from
another language's list is never an interruption either. A single "yes" and its translations are left
out on purpose: said over voice's last words, it's often the answer to the question it was asking.
"""

import re

BACKCHANNELS = {
    "en": ["mm", "mhm", "mm-hm", "mm-hmm", "mm hmm", "uh-huh", "uh huh", "hm", "hmm", "ok", "okay", "yeah", "yep", "yup",
           "right", "sure", "alright", "all right", "i see", "got it", "cool", "nice", "great", "uh", "um", "ah", "oh"],
    "he": ["אהה", "אה", "אוקיי", "אוקי", "בסדר", "נכון", "יופי", "סבבה", "מממ", "ממ", "הממ", "ברור", "אה הא", "כן כן"],
    "es": ["ajá", "aja", "vale", "claro", "bueno", "ya", "sí sí", "exacto", "vale vale", "eh", "mmm"],
    "fr": ["ouais", "d'accord", "dac", "ok", "bon", "ah bon", "je vois", "exactement", "voilà", "hum", "euh", "oui oui"],
    "it": ["sì sì", "certo", "va bene", "giusto", "esatto", "ah", "ecco", "capito", "eh", "mmm", "d'accordo"],
    "pt": ["aham", "uhum", "tá", "ta", "certo", "claro", "beleza", "sim sim", "pois", "pois é", "entendi", "hum"],
    "hi": ["हाँ हाँ", "हां हां", "अच्छा", "ठीक", "ठीक है", "सही", "हम्म", "हूँ", "हम", "बिल्कुल", "acha", "theek hai"],
}


def _norm(text: str) -> str:
    """Lower case, letters and spaces only (a hyphen or apostrophe joins its word), each run of one letter cut
    to one, so "Mm-hmm.", "mhm" and "Mmm hmm" all match: "mhm", "mhm", "m hm"."""
    text = re.sub(r"[-'’]", "", text.lower())
    text = "".join(c if c.isalpha() or c.isspace() or "ऀ" <= c <= "ॿ" else " " for c in text)  # Devanagari's marks too
    return re.sub(r"(\w)\1+", r"\1", " ".join(text.split()))


_PHRASES = {_norm(p) for words in BACKCHANNELS.values() for p in words}
_LONGEST = max(len(p.split()) for p in _PHRASES)


def is_backchannel(text: str) -> bool:
    """Every word of text is a backchannel (none at all is not one: there's nothing to keep talking through)."""
    words = _norm(text).split()
    if not words:
        return False
    i = 0
    while i < len(words):
        n = next((n for n in range(min(_LONGEST, len(words) - i), 0, -1) if " ".join(words[i:i + n]) in _PHRASES), 0)
        if not n:
            return False
        i += n
    return True
