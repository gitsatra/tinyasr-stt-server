"""Dual-pack Persian/English code-switching transcription for TinyASR.

This module combines two TinyASR packs on the same audio:

* the Persian ``fa`` pack (specialist Persian model, used as baseline and as
  a fallback for segments the bilingual pack omits);
* the bilingual ``en-fa`` pack used with ``language=['en']`` for the full
  English pass, and in auto-language mode (``language=None``) to verify gaps,
  fallbacks and crop candidates.

It uses no user-maintained glossary or manual term list: English detection is
acoustic (the English pack running with ``language=['en']`` and independent
auto-language verification crops). Built-in stopword/function-word guards and
an optional system English dictionary penalty (for example
``/usr/share/dict/words`` or hunspell, when installed) reduce false
replacements; none of these are user-editable word lists. The same merger
works for any base language whose TinyASR pack includes base plus English (for
example ``en-ru-uk``), with optional extra-language passes.

Algorithm (all local, audio never leaves the machine):

1. Two full-audio passes: the base pack (``fa``) and the bilingual pack
   restricted to ``en`` (``en-fa``).  When they are distinct model instances
   the passes run concurrently; the ``fa`` pass supplies the baseline
   text/timestamps and the English pass fills gaps and refines candidates.
2. Gaps between baseline words (>= 0.45 s) are checked against the full-audio
   English pass; a multi-word or substantial English phrase found entirely in
   the gap is inserted there.  If no English phrase is found, words from the
   ``fa`` pass that the bilingual baseline omitted are restored as a fallback
   so no speech is silently dropped.
3. General accuracy gating (no domain term list) corroborates English with
   independent evidence. An all-English fallback is allowed only for
   substantive content (multiple content tokens or a single
   technical/acronym/numeric token) and must agree with an auto-language crop.
   Gap insertions and crop replacements require token support from both the
   full ``en`` pass and an auto-language crop (Persian-only auto-language
   pieces are never treated as English). Lone lowercase/function words and
   unsupported crops are rejected.
4. Short audio crops around remaining Persian-script baseline words are run
   through the ``en-fa`` pack in auto-language mode (plain padding 80/200 ms,
   then a 200 ms silence-padded crop).  A candidate is accepted only when its
   rough phonetic similarity to the Persian-script word passes a threshold and
   the Persian word has at least three consonant skeleton letters.  Two
   adjacent Persian words can also be replaced by a two-word English phrase
   (e.g. "pull request") when both words pass the phonetic alignment test.
5. Original punctuation and word order/timestamps are preserved.
"""

from __future__ import annotations

import concurrent.futures
import os
import re
import sys
import time
import wave
from array import array
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterable

SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2
ENGLISH_THRESHOLD = 0.80
PAIR_THRESHOLD = 0.60
MIN_GAP_SEC = 0.45
MIN_SKELETON = 3
# Full-pass support must align with the word/crop timestamp. TinyASR word
# timestamps are coarse, so allow a small acoustic alignment window.
SUPPORT_TOLERANCE_SEC = 0.45
EN_FUNCTION_WORDS = frozenset(
    """a an the and or but if because as of in on at to for with from by about
    into over after before under above between through during without within
    along across behind beyond near off out up down again further then once
    here there when where why how all any both each few more most other some
    such no nor not only own same than too very can will just don should now
    is are was were be been being have has had having do does did doing would
    could might must shall may i me my mine myself you your yours yourself he
    him his himself she her hers herself it its itself we us our ours ourselves
    they them their theirs themselves this that these those who whom whose
    which what while""".split()
)

FA_STOPWORDS = set(
    """و در به از که این آن را با برای تا بر روی هم می‌شود می‌کند هست است بود شد
    کرد کردم کردی کردیم کنند می‌کنم می‌کنی می‌کنیم می‌کند نیست نه بله اگر چون ولی
    اما یا هر یک چه چی کی کجا چطور خوب خیلی دیگه دیگر من تو او ما شما آنها اون
    این‌که برایم برایت برایش بعد قبل روی زیر حال همین همون یکم یه یه‌کم""".split()
)

PERSIAN_MAP = {
    "ا": "a", "آ": "a", "أ": "a", "إ": "a", "ب": "b", "پ": "p", "ت": "t",
    "ث": "s", "ج": "j", "چ": "ch", "ح": "h", "خ": "kh", "د": "d", "ذ": "z",
    "ر": "r", "ز": "z", "ژ": "zh", "س": "s", "ش": "sh", "ص": "s", "ض": "z",
    "ط": "t", "ظ": "z", "ع": "", "غ": "gh", "ف": "f", "ق": "gh", "ک": "k",
    "گ": "g", "ل": "l", "م": "m", "ن": "n", "و": "v", "ه": "h", "ی": "y",
    "ي": "y", "ك": "k", "ة": "h", "ؤ": "v", "ئ": "y", "ء": "",
}
EDGE_PUNCT = ".,;:!?،؛؟…()[]{}<>«»\"'`-–—*_"
PERSIAN_LETTER_RE = re.compile(r"[\u0600-\u06ff]")
LATIN_RE = re.compile(r"[A-Za-z]")
NON_LATIN_SCRIPT_RE = re.compile(
    r"[\u0370-\u03ff\u0400-\u04ff\u0590-\u05ff\u0600-\u06ff\u0900-\u097f]"
)

# Lightweight transliteration tables for scripts other than Persian/Arabic.
# They only need to be good enough for consonant-skeleton phonetic matching
# against English crop candidates (not for display).
CYRILLIC_MAP = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "i", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "і": "i", "ї": "yi", "є": "ye", "ґ": "g", "ў": "u",
}
GREEK_MAP = {
    "α": "a", "β": "v", "γ": "g", "δ": "d", "ε": "e", "ζ": "z", "η": "i",
    "θ": "th", "ι": "i", "κ": "k", "λ": "l", "μ": "m", "ν": "n", "ξ": "ks",
    "ο": "o", "π": "p", "ρ": "r", "σ": "s", "ς": "s", "τ": "t", "υ": "i",
    "φ": "f", "χ": "kh", "ψ": "ps", "ω": "o",
}
HEBREW_MAP = {
    "א": "", "ב": "b", "ג": "g", "ד": "d", "ה": "h", "ו": "v", "ז": "z",
    "ח": "kh", "ט": "t", "י": "y", "כ": "k", "ך": "k", "ל": "l", "מ": "m",
    "ם": "m", "נ": "n", "ן": "n", "ס": "s", "ע": "", "פ": "p", "ף": "p",
    "צ": "ts", "ץ": "ts", "ק": "k", "ר": "r", "ש": "sh", "ת": "t",
}
DEVANAGARI_MAP = {
    "अ": "a", "आ": "a", "इ": "i", "ई": "i", "उ": "u", "ऊ": "u", "ए": "e",
    "ऐ": "ai", "ओ": "o", "औ": "au", "क": "k", "ख": "kh", "ग": "g",
    "घ": "gh", "ङ": "ng", "च": "ch", "छ": "chh", "ज": "j", "झ": "jh",
    "ञ": "ny", "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n",
    "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n", "प": "p",
    "फ": "ph", "ब": "b", "भ": "bh", "म": "m", "य": "y", "र": "r",
    "ल": "l", "व": "v", "श": "sh", "ष": "sh", "स": "s", "ह": "h",
}
ARABIC_STOPWORDS = set(
    """في من على إلى عن أن إن كان كانت هذا هذه ذلك التي الذي مع بعد قبل
    لا ما هو هي هم نحن أنا أنت كل بعض غير حتى أو أم ثم لكن كي كيف أين""".split()
)
RUSSIAN_STOPWORDS = set(
    """и в во не что он на я с со как а то все она так его но да ты к у
    же вы за бы по только ее мне было вот от меня еще нет о из ему
    теперь когда даже ну вдруг ли если уже или ни быть был него до вас
    нибудь опять уж вам ведь там потом себя ничего ей может они тут где
    есть надо ней для мы тебя их чем была сам чтоб без будто чего раз
    тоже себе под будет ж тогда кто этот того потому этого какой совсем
    ним здесь этом один почти мой тем чтобы нее сейчас были куда зачем
    сказать всех никогда сегодня можно при наконец два об другой хоть
    после над больше тот через эти нас про всего них какая много разве
    три эту моя впрочем хорошо свою этой перед иногда лучше чуть том
    нельзя такой им более всегда конечно всю между""".split()
)


@dataclass(slots=True)
class DualWord:
    text: str
    start: float
    end: float
    join: bool = False
    source: str = "baseline"
    score: float = 0.0


def has_persian(text: str) -> bool:
    return bool(PERSIAN_LETTER_RE.search(text or ""))


def _strip_marks(text: str) -> str:
    text = text.replace("ي", "ی").replace("ك", "ک").replace("ة", "ه")
    text = re.sub(r"[\u200c\u200d\u200e\u200f]", "", text)
    return re.sub(r"[\u064b-\u065f\u0670]", "", text)


def _core(text: str) -> str:
    return (text or "").strip(EDGE_PUNCT + " \t\n")


def _trailing_punct(text: str) -> str:
    m = re.search(r"[.,;:!?،؛؟…]+$", text or "")
    return m.group(0) if m else ""


def persian_phone(word: str) -> str:
    out: list[str] = []
    for ch in _strip_marks(word):
        if "\u0600" <= ch <= "\u06ff":
            out.append(PERSIAN_MAP.get(ch, ""))
        elif ch.isascii() and ch.isalpha():
            out.append(ch.lower())
        elif ch.isdigit():
            out.append(ch)
    return "".join(out)


def _transliterate(word: str) -> str:
    out: list[str] = []
    for ch in _strip_marks(word):
        low = ch.lower()
        if "\u0600" <= ch <= "\u06ff":
            out.append(PERSIAN_MAP.get(ch, ""))
        elif "\u0400" <= ch <= "\u04ff":
            out.append(CYRILLIC_MAP.get(low, ""))
        elif "\u0370" <= ch <= "\u03ff":
            out.append(GREEK_MAP.get(low, ""))
        elif "\u0590" <= ch <= "\u05ff":
            out.append(HEBREW_MAP.get(ch, ""))
        elif "\u0900" <= ch <= "\u097f":
            out.append(DEVANAGARI_MAP.get(ch, ""))
        elif ch.isascii() and ch.isalpha():
            out.append(low)
        elif ch.isdigit():
            out.append(ch)
    return "".join(out)


def base_phone(word: str) -> str:
    """Phonetic skeleton source for any supported base script.

    Persian keeps the exact historical mapping (so existing thresholds and
    golden cases are unchanged); Cyrillic/Greek/Hebrew/Devanagari are
    transliterated first; Latin is already phonetic-ish.
    """
    text = _strip_marks(word or "")
    if PERSIAN_LETTER_RE.search(text):
        return persian_phone(text)
    if re.search(r"[\u0370-\u05ff\u0900-\u097f]", text):
        latin = _transliterate(text)
        return english_phone(latin) if latin else ""
    return english_phone(text)


def has_base_script(text: str) -> bool:
    return bool(NON_LATIN_SCRIPT_RE.search(text or ""))


def english_phone(word: str) -> str:
    w = re.sub(r"[^a-z0-9]", "", (word or "").lower())
    w = w.replace("tion", "shn").replace("sion", "shn")
    w = w.replace("ph", "f").replace("th", "t").replace("ck", "k")
    w = w.replace("qu", "kw").replace("x", "ks").replace("q", "k")
    w = re.sub(r"c(?=[eiy])", "s", w)
    w = w.replace("c", "k").replace("w", "v")
    return re.sub(r"(.)\1+", r"\1", w)


_DICT_WORDS: set[str] | None = None
_DICT_LOADED = False


def _dictionary() -> set[str]:
    """Optional system English word list used only to sanity-check output.

    Detection itself is purely acoustic.  This guards against clearly
    non-English garbage from the crop pass (e.g. "Manception") and is skipped
    gracefully when no word list is installed.
    """
    global _DICT_WORDS, _DICT_LOADED
    if _DICT_LOADED:
        return _DICT_WORDS or set()
    _DICT_LOADED = True
    candidates = [
        os.environ.get("TINYASR_DICT_PATH") or "",
        "/usr/share/dict/words",
        "/usr/share/hunspell/en_US.dic",
    ]
    for raw in candidates:
        if not raw:
            continue
        path = Path(raw)
        if not path.is_file():
            continue
        try:
            words = set()
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                token = line.strip().split("/")[0].lower()
                if token and token.isalpha():
                    words.add(token)
            if words:
                _DICT_WORDS = words
                return words
        except OSError:
            continue
    _DICT_WORDS = set()
    return _DICT_WORDS


def lexicon_penalty(text: str) -> float:
    words = _dictionary()
    if not words:
        return 0.0
    penalty = 0.0
    tokens = re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", text or "")
    seen: set[str] = set()
    for token in tokens:
        key = token.lower()
        if key in seen:
            continue
        seen.add(key)
        if len(token) <= 2:
            continue
        if any(ch.isupper() for ch in token[1:]):  # camelCase / acronym-ish
            continue
        if token.isupper():
            continue
        base = re.sub(r"'(s|re|ve|ll|d|t)$", "", key)
        if key in words or base in words:
            continue
        penalty += 0.22
    return round(min(penalty, 0.44), 4)


def skeleton(phone: str) -> str:
    return "".join(ch for ch in phone if ch not in "aeiou")


def similarity(fa_word: str, en_text: str) -> float:
    """Rough consonant-skeleton + full-string phonetic similarity (0..1)."""
    pfa = base_phone(fa_word)
    pen = english_phone(en_text)
    if not pfa or not pen:
        return 0.0
    sfa, sen = skeleton(pfa), skeleton(pen)
    if not sfa or not sen:
        return 0.0
    sk = SequenceMatcher(None, sfa, sen).ratio()
    full = SequenceMatcher(None, pfa, pen).ratio()
    return round(0.65 * sk + 0.35 * full, 4)


def _has_latin(text: str) -> bool:
    return bool(LATIN_RE.search(text or ""))


def _word_count(text: str) -> int:
    return len([p for p in re.split(r"\s+", text.strip()) if p])


def _raw_tokens(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9]+", text or "")


def _token_key(text: str) -> list[str]:
    return [tok.lower() for tok in _raw_tokens(text)]


def _content_token(token: str) -> bool:
    """Whether one token carries enough information to stand as English.

    This is a generic lexical/shape guard (not a domain word list): digits,
    acronyms, camelCase/product-shaped names and ordinary words of three or
    more letters all count; short function words do not.
    """
    raw = token or ""
    letters = re.sub(r"[^A-Za-z]", "", raw)
    digits = re.sub(r"[^0-9]", "", raw)
    if digits:
        return True
    if not letters:
        return False
    if len(letters) >= 2 and letters.isupper():
        return True
    if re.search(r"(?<=[a-z])[A-Z]", raw):
        return True
    return len(letters) >= 3 and raw.lower() not in EN_FUNCTION_WORDS


def _technical_token(token: str) -> bool:
    """Acronym, product/camelCase or numeric token (generic shape test)."""
    raw = token or ""
    letters = re.sub(r"[^A-Za-z]", "", raw)
    digits = re.sub(r"[^0-9]", "", raw)
    if digits:
        return True
    if len(letters) >= 2 and letters.isupper():
        return True
    if re.search(r"(?<=[a-z])[A-Z]", raw):
        return True
    return bool(re.search(r"[A-Za-z].*[A-Z]", letters)) and not letters.islower()


def _has_content_token(text: str) -> bool:
    return any(_content_token(tok) for tok in _raw_tokens(text))


def _tokens_supported(candidate_text: str, supporting_texts: list[str]) -> bool:
    """True when candidate tokens are corroborated by supporting pass tokens.

    The full en-fa pass and the auto-language crop pass must agree on the
    actual English content, not merely on there being some English nearby.
    A single content token must match exactly.  Longer phrases may differ in
    one word (for example a model transcribing "read" in the full pass and
    "ready" on the crop) as long as most content tokens still align in order.
    """
    cand = _token_key(candidate_text)
    if not cand or not _has_content_token(candidate_text):
        return False
    support: list[str] = []
    for text in supporting_texts:
        support.extend(_token_key(text))
    if not support:
        return False
    # First try an exact contiguous match (normal case).
    n = len(cand)
    for i in range(0, len(support) - n + 1):
        if support[i : i + n] == cand:
            return True
    # Corroborate content tokens in order, tolerating one variant word in a
    # longer phrase while never accepting an unrelated single word.
    raw_content = [tok for tok in _raw_tokens(candidate_text) if _content_token(tok)]
    content = [tok.lower() for tok in raw_content]
    if not content:
        return False
    if len(content) <= 2:
        # Short candidates (one/two content tokens) need exact token support.
        pos = 0
        for token in cand:
            try:
                pos = support.index(token, pos) + 1
            except ValueError:
                return False
        return True
    pos = 0
    matched = 0
    for token in content:
        try:
            pos = support.index(token, pos) + 1
            matched += 1
        except ValueError:
            continue
    return matched >= 2 and matched / len(content) >= 0.70


def _english_supported(
    candidate_text: str,
    target_start: float,
    target_end: float,
    en_words: list[DualWord],
    *,
    tolerance: float = SUPPORT_TOLERANCE_SEC,
) -> bool:
    if not candidate_text or not _has_content_token(candidate_text):
        return False
    nearby = [
        w
        for w in en_words or []
        if w.end >= target_start - tolerance and w.start <= target_end + tolerance
    ]
    if not nearby:
        return False
    nearby.sort(key=lambda w: (w.start, w.end))
    return _tokens_supported(candidate_text, [w.text for w in nearby])


def _nearby_en_words(
    target_start: float,
    target_end: float,
    en_words: list[DualWord] | None,
    *,
    tolerance: float = SUPPORT_TOLERANCE_SEC,
) -> list[DualWord]:
    if not en_words:
        return []
    return [
        w
        for w in en_words
        if w.end >= target_start - tolerance and w.start <= target_end + tolerance
    ]


def _english_baseline_content_ok(en_words: list[DualWord]) -> bool:
    """Bias to the base language when the base pass produced no words.

    English-only fallback is allowed for coherent content (two or more content
    tokens, or a single technical/acronym/numeric token).  A lone ordinary
    lowercase word is not enough evidence to turn a base-language utterance
    into English.
    """
    tokens = []
    for w in en_words or []:
        tokens.extend(_raw_tokens(w.text))
    content = [t for t in tokens if _content_token(t)]
    if not content:
        return False
    if len(content) >= 2:
        return True
    return _technical_token(content[0])


def _apply_punct(candidate: str, original: str) -> str:
    candidate = candidate.strip()
    orig_p = _trailing_punct(original)
    cand_p = _trailing_punct(candidate)
    if not orig_p:
        # Preserve the original punctuation state: an English candidate from a
        # crop often carries synthetic trailing punctuation that would end up
        # in the middle of a Persian sentence.
        return candidate.rstrip(EDGE_PUNCT + " ")
    if not cand_p:
        p = orig_p.replace("؟", "?").replace("،", ",").replace("؛", ";")
        return candidate + p
    return candidate


def _load_pcm(path: Path) -> bytes:
    """Decode local audio to 16 kHz mono s16le PCM.

    PCM WAV files (the dictation client's format) are read directly with the
    stdlib ``wave`` module, avoiding a full PyAV/FFmpeg decode and its thread
    pool.  Other formats/rates fall back to PyAV.
    """
    try:
        with wave.open(str(path), "rb") as wav:
            if (
                wav.getnchannels() == 1
                and wav.getsampwidth() == 2
                and wav.getframerate() == SAMPLE_RATE
            ):
                return wav.readframes(wav.getnframes())
    except (wave.Error, EOFError, OSError):
        pass
    import av  # imported lazily; server venv provides it

    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    chunks: list[bytes] = []
    with path.open("rb") as handle, av.open(
        handle, options={"protocol_whitelist": "pipe"}
    ) as container:
        if not container.streams.audio:
            raise ValueError(f"no audio stream in {path}")
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(bytes(memoryview(out.planes[0])[: out.samples * 2]))
        for out in resampler.resample(None):
            chunks.append(bytes(memoryview(out.planes[0])[: out.samples * 2]))
    return b"".join(chunks)


def _write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)


def _pcm_s16le_to_f32(pcm: bytes) -> bytes:
    """Convert 16 kHz mono s16le PCM to the float32 bytes TinyASR consumes."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if sys.byteorder != "little":
        samples.byteswap()
    floats = array("f", samples)
    for index in range(len(floats)):
        floats[index] /= 32768.0
    if sys.byteorder != "little":
        floats.byteswap()
    return floats.tobytes()


class _NativeWord:
    __slots__ = ("text", "start", "end", "join")

    def __init__(self, values: tuple[Any, ...]) -> None:
        self.text = str(values[0] or "")
        self.start = float(values[1] or 0.0)
        self.end = float(values[2] or 0.0)
        self.join = bool(values[3]) if len(values) > 3 else False


class _NativePiece:
    __slots__ = ("language", "words")

    def __init__(self, language: str, words: tuple[_NativeWord, ...]) -> None:
        self.language = language
        self.words = words


class _NativeResult:
    __slots__ = ("pieces", "words")

    def __init__(self, pieces: tuple[_NativePiece, ...]) -> None:
        self.pieces = pieces
        self.words = tuple(word for piece in pieces for word in piece.words)


def _is_native_model(model: Any) -> bool:
    native = getattr(model, "_native", None)
    return (
        native is not None
        and callable(getattr(native, "transcribe", None))
        and callable(getattr(model, "_languages", None))
    )


def _native_transcribe(model: Any, f32_pcm: bytes, language: Any) -> _NativeResult:
    """Run TinyASR's native entry point on already-decoded float32 PCM.

    The public ``Model.transcribe(path)`` decodes the file through PyAV on
    every call.  Dual passes and verification crops all start from the same
    in-memory PCM, so decoding once (and skipping crop temp files) avoids
    repeated FFmpeg work while producing the same pieces/words.  Fake models
    in unit tests do not expose ``_native`` and keep the public path.
    """
    # TinyASR's public wrapper streams 1024-sample float32 frames decoded by
    # PyAV; segment boundaries (and therefore punctuation/word joins) depend
    # on those frames, so feed the identical 1024-sample framing.
    chunk_bytes = 1024 * 4
    chunks = (
        f32_pcm[start : start + chunk_bytes]
        for start in range(0, len(f32_pcm), chunk_bytes)
    )
    raw = model._native.transcribe(chunks, model._languages(language))
    pieces: list[_NativePiece] = []
    for entry in raw:
        code = str(entry[0] or "")
        words = tuple(_NativeWord(item) for item in (entry[1] or ()))
        pieces.append(_NativePiece(code, words))
    return _NativeResult(tuple(pieces))


def _transcribe_model(
    model: Any, path: Path, language: Any, f32_pcm: bytes | None
) -> Any:
    if f32_pcm is not None and _is_native_model(model):
        try:
            return _native_transcribe(model, f32_pcm, language)
        except Exception:
            pass
    return model.transcribe(path, language=language)


def _transcribe_pcm(
    model: Any, tmp_path: Path, pcm: bytes, language: Any
) -> Any:
    if pcm and _is_native_model(model):
        try:
            return _native_transcribe(model, _pcm_s16le_to_f32(pcm), language)
        except Exception:
            pass
    _write_wav(tmp_path, pcm)
    return model.transcribe(tmp_path, language=language)


def _as_dual_words(result: Any, source: str = "baseline") -> list[DualWord]:
    words: list[DualWord] = []
    for raw in getattr(result, "words", ()) or ():
        words.append(
            DualWord(
                text=str(getattr(raw, "text", "") or ""),
                start=float(getattr(raw, "start", 0.0) or 0.0),
                end=float(getattr(raw, "end", 0.0) or 0.0),
                join=bool(getattr(raw, "join", False)),
                source=source,
            )
        )
    return words


def _as_auto_en_words(result: Any, source: str = "crop-en") -> list[DualWord]:
    """Extract only English-language pieces from an auto-language result.

    The bilingual ``en-fa`` model is asked without a forced language for
    gap/crop verification.  If it chooses Persian for a crop, that Persian
    piece is deliberately not turned into an English candidate.  Results from
    lightweight test doubles that do not expose ``pieces`` keep all words.
    """
    pieces = getattr(result, "pieces", None)
    if not pieces:
        return _as_dual_words(result, source)
    words: list[DualWord] = []
    for piece in pieces:
        language = str(getattr(piece, "language", "") or "").lower()
        if language and language != "en":
            continue
        for raw in getattr(piece, "words", ()) or ():
            words.append(
                DualWord(
                    text=str(getattr(raw, "text", "") or ""),
                    start=float(getattr(raw, "start", 0.0) or 0.0),
                    end=float(getattr(raw, "end", 0.0) or 0.0),
                    join=bool(getattr(raw, "join", False)),
                    source=source,
                )
            )
    return words


def _is_substantial_en(seq: list[DualWord]) -> bool:
    if not seq:
        return False
    joined = " ".join(w.text for w in seq)
    if not _has_content_token(joined):
        return False
    alnum = re.sub(r"[^A-Za-z0-9]", "", joined)
    if len(seq) >= 2:
        return len(alnum) >= 4
    only = _core(seq[0].text)
    if not only:
        return False
    # A single acronym/product/numeric token is substantive even when its
    # TinyASR word interval is very short (for example "ADS" or "4.1").
    if _technical_token(only):
        return len(re.sub(r"[^A-Za-z0-9]", "", only)) >= 2
    letters = re.sub(r"[^A-Za-z]", "", only)
    return len(letters) >= 4 and (seq[0].end - seq[0].start) >= 0.12


class DualTranscriber:
    """Runs the dual-pack merge on one audio file."""

    def __init__(
        self,
        fa_pack: str = "fa",
        en_pack: str = "en-fa",
        threshold: float = ENGLISH_THRESHOLD,
        pair_threshold: float = PAIR_THRESHOLD,
        base_language: str = "fa",
        base_pack: str | None = None,
    ) -> None:
        self.fa_pack = fa_pack
        self.base_pack = base_pack or fa_pack
        self.en_pack = en_pack
        self.base_language = (base_language or "fa").strip().lower()
        self.threshold = threshold
        self.pair_threshold = pair_threshold

    # -- public -----------------------------------------------------------
    def transcribe(
        self,
        path: str | Path,
        *,
        fa_model: Any,
        enfa_model: Any | None,
        work_dir: str | Path,
        debug: bool = False,
        extra_models: list[tuple[str, Any]] | None = None,
    ) -> dict[str, Any]:
        started = time.time()
        path = Path(path)
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp_path = work_dir / f"tinyasr-dual-{int(time.time() * 1000)}-{id(self) & 0xFFFF}.wav"
        try:
            kwargs: dict[str, Any] = {
                "started": started,
                "fa_model": fa_model,
                "enfa_model": enfa_model,
                "work_dir": work_dir,
                "tmp_path": tmp_path,
                "debug": debug,
            }
            if extra_models:
                kwargs["extra_models"] = extra_models
            return self._transcribe_inner(path, **kwargs)
        finally:
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _transcribe_inner(
        self,
        path: Path,
        *,
        started: float,
        fa_model: Any,
        enfa_model: Any | None,
        work_dir: Path,
        tmp_path: Path,
        debug: bool,
        extra_models: list[tuple[str, Any]] | None = None,
    ) -> dict[str, Any]:
        passes: dict[str, Any] = {}
        warnings: list[str] = []
        replacements: list[dict[str, Any]] = []
        gaps: list[dict[str, Any]] = []

        # Base pass: the specialist model for the requested base language.
        base_lang = self.base_language
        base_languages = getattr(fa_model, "languages", None)
        base_language_arg = (
            [base_lang]
            if base_lang and base_lang != "fa" and base_languages and base_lang in base_languages
            else None
        )
        enfa_available = enfa_model is not None and base_lang != "en"

        pcm: bytes | None = None
        f32_pcm: bytes | None = None
        total = 0.0
        pcm_checked = False
        f32_checked = False
        en_words: list[DualWord] = []

        def _ensure_pcm() -> bytes | None:
            nonlocal pcm, total, pcm_checked
            if not pcm_checked:
                pcm_checked = True
                try:
                    pcm = _load_pcm(path)
                    total = len(pcm) / BYTES_PER_SECOND
                except Exception:
                    pcm = None
                    total = max((w.end for w in en_words), default=0.0)
            return pcm

        def _ensure_f32() -> bytes | None:
            nonlocal f32_pcm, f32_checked
            if not f32_checked:
                f32_checked = True
                raw = _ensure_pcm()
                if raw:
                    try:
                        f32_pcm = _pcm_s16le_to_f32(raw)
                    except Exception:
                        f32_pcm = None
            return f32_pcm

        native_base = _is_native_model(fa_model)
        native_en = enfa_available and _is_native_model(enfa_model)
        native_f32 = _ensure_f32() if (native_base or native_en) else None

        def _base_pass() -> Any:
            return _transcribe_model(
                fa_model,
                path,
                base_language_arg,
                native_f32 if native_base else None,
            )

        def _en_pass() -> list[DualWord]:
            result = _transcribe_model(
                enfa_model, path, ["en"], native_f32 if native_en else None
            )
            return _as_dual_words(result, "base:en")

        enfa_ok = enfa_model is not None
        enfa_exc: Exception | None = None
        # The two packs are independent model instances; TinyASR releases the
        # GIL during native inference, so running them together cuts long-audio
        # latency nearly in half.  Never run the same instance concurrently.
        if enfa_available and enfa_model is not fa_model:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=2, thread_name_prefix="tinyasr-dual"
            ) as pool:
                base_future = pool.submit(_base_pass)
                en_future = pool.submit(_en_pass)
                try:
                    base_result = base_future.result()
                except BaseException:
                    try:
                        en_future.result()
                    except BaseException:
                        pass
                    raise
                try:
                    en_words = en_future.result()
                except Exception as exc:  # noqa: BLE001 - fall back to base pack
                    enfa_exc = exc
        else:
            base_result = _base_pass()
            if enfa_available:
                try:
                    en_words = _en_pass()
                except Exception as exc:  # noqa: BLE001 - fall back to base pack
                    enfa_exc = exc
        if enfa_exc is not None:
            warnings.append(f"{self.en_pack} pass failed: {enfa_exc!r}")
            enfa_ok = False
            en_words = []
        base_source = (
            "fa" if self.base_pack == "fa" and base_lang == "fa"
            else f"{self.base_pack}:{base_lang}"
        )
        fa_words = _as_dual_words(base_result, base_source)
        extra_words: list[DualWord] = []
        for extra_lang, extra_model in extra_models or []:
            if not extra_lang or extra_lang == base_lang or extra_lang == "en":
                continue
            try:
                extra_result = _transcribe_model(
                    extra_model,
                    path,
                    [extra_lang],
                    _ensure_f32() if _is_native_model(extra_model) else None,
                )
                extra_words.extend(
                    _as_dual_words(extra_result, f"extra:{extra_lang}")
                )
            except Exception as exc:  # noqa: BLE001 - optional extra language
                warnings.append(f"{extra_lang} extra pass failed: {exc!r}")
        passes["base_chars"] = len(_result_text_from_words(fa_words))
        passes["english_words"] = len(en_words)
        # Backward-compatible aliases for existing verbose_json/log consumers.
        passes["fa_chars"] = passes["base_chars"]
        passes["enfa_en_words"] = passes["english_words"]

        baseline_source = base_source
        if fa_words:
            baseline = [replace(w, source="baseline") for w in fa_words]
        elif en_words and self._english_baseline_ok(
            en_words,
            enfa_model if enfa_ok else None,
            _ensure_pcm(),
            total,
            tmp_path,
        ):
            baseline_source = "base:en"
            baseline = [replace(w, source="gap-en") for w in en_words]
        else:
            baseline_source = "base:en"
            baseline = []

        # -- step 2: gaps between baseline words ---------------------------
        result: list[DualWord] = []
        prev_end = 0.0
        fallback_words = fa_words + extra_words
        gap_source = "multi" if extra_words else baseline_source
        gap_model = enfa_model if enfa_ok else None
        if en_words and baseline and baseline_source != "base:en":
            _ensure_pcm()
        if baseline:
            leading = self._gap_words(
                0.0,
                baseline[0].start,
                en_words,
                fallback_words,
                gap_source,
                baseline,
                en_model=gap_model,
                pcm=pcm,
                total=total,
                tmp_path=tmp_path,
            )
            for item in leading:
                result.append(item)
                gaps.append(
                    {
                        "start": round(item.start, 3),
                        "end": round(item.end, 3),
                        "text": item.text,
                        "source": item.source,
                    }
                )
        for idx, word in enumerate(baseline):
            gap_start, gap_end = prev_end, word.start
            if idx > 0 and gap_end - gap_start >= MIN_GAP_SEC:
                inserted = self._gap_words(
                    gap_start,
                    gap_end,
                    en_words,
                    fallback_words,
                    gap_source,
                    baseline,
                    en_model=gap_model,
                    pcm=pcm,
                    total=total,
                    tmp_path=tmp_path,
                )
                for item in inserted:
                    result.append(item)
                    gaps.append(
                        {
                            "start": round(item.start, 3),
                            "end": round(item.end, 3),
                            "text": item.text,
                            "source": item.source,
                        }
                    )
            result.append(word)
            prev_end = max(prev_end, word.end)

        # Trailing English phrase after the last base word.
        if en_words and baseline and baseline_source != "base:en":
            _ensure_pcm()
            trailing_total = total if pcm is not None else max(
                (w.end for w in en_words), default=prev_end
            )
            if trailing_total - prev_end >= MIN_GAP_SEC:
                trailing = self._gap_words(
                    prev_end,
                    trailing_total,
                    en_words,
                    [],
                    gap_source,
                    baseline,
                    en_model=gap_model,
                    pcm=pcm,
                    total=total,
                    tmp_path=tmp_path,
                )
                for item in trailing:
                    if result and result[-1].source == "gap-en":
                        continue
                    result.append(item)
                    gaps.append(
                        {
                            "start": round(item.start, 3),
                            "end": round(item.end, 3),
                            "text": item.text,
                            "source": item.source,
                        }
                    )

        # -- steps 3/4: crop refinement ------------------------------------
        needs_refinement = False
        if enfa_model is not None and enfa_ok and en_words and result:
            for idx, word in enumerate(result):
                if self._eligible(word):
                    needs_refinement = True
                    break
                if idx + 1 < len(result):
                    nxt = result[idx + 1]
                    if (
                        has_base_script(word.text)
                        and has_base_script(nxt.text)
                        and not _has_latin(word.text)
                        and not _has_latin(nxt.text)
                    ):
                        needs_refinement = True
                        break
        if needs_refinement:
            if pcm is None:
                _ensure_pcm()
            if pcm is not None:
                result = self._refine_words(
                    result,
                    pcm,
                    total,
                    enfa_model,
                    tmp_path,
                    replacements,
                    debug,
                    en_words=en_words,
                )
        pcm = pcm or b""

        text = _words_to_text(result)
        elapsed = round(time.time() - started, 3)
        return {
            "text": text,
            "words": [
                {
                    "word": w.text,
                    "start": round(w.start, 3),
                    "end": round(w.end, 3),
                    "join": w.join,
                    "source": w.source,
                }
                for w in result
            ],
            "packs": [self.base_pack]
            + ([self.en_pack] if enfa_ok and self.en_pack != self.base_pack else []),
            "baseline": baseline_source,
            "base_language": base_lang,
            "passes": passes,
            "gaps": gaps,
            "replacements": replacements,
            "warnings": warnings,
            "elapsed_sec": elapsed,
        }

    # -- English evidence checks ------------------------------------------
    def _english_baseline_ok(
        self,
        en_words: list[DualWord],
        en_model: Any | None,
        pcm: bytes | None,
        total: float,
        tmp_path: Path | None,
    ) -> bool:
        """Gate an all-English fallback when the base pass found no words."""
        if not _english_baseline_content_ok(en_words):
            return False
        if en_model is None or not pcm or total <= 0 or tmp_path is None:
            return True
        first = min(w.start for w in en_words)
        last = max(w.end for w in en_words)
        a = max(0.0, first - 0.15)
        b = min(total, max(last, first + 0.20) + 0.15)
        if b - a < 0.25:
            center = (a + b) / 2.0
            a = max(0.0, min(a, center - 0.125))
            b = min(total, max(b, center + 0.125))
        if b - a < 0.12:
            return False
        raw = pcm[int(a * SAMPLE_RATE) * 2 : int(b * SAMPLE_RATE) * 2]
        if not raw:
            return False
        try:
            result = _transcribe_pcm(en_model, tmp_path, raw, None)
        except Exception:
            return False
        auto_words = self._absolute(
            _as_auto_en_words(result, "auto-en"), a, 0.0
        )
        if not auto_words:
            return False
        joined = " ".join(w.text for w in en_words)
        return _tokens_supported(joined, [w.text for w in auto_words])

    def _verify_gap_english(
        self,
        inside_en: list[DualWord],
        en_model: Any | None,
        pcm: bytes | None,
        total: float,
        tmp_path: Path | None,
    ) -> bool:
        """Corroborate gap candidates with an independent auto-language crop."""
        joined = " ".join(w.text for w in inside_en)
        if not _tokens_supported(joined, [joined]):
            return False
        if en_model is None or not pcm or total <= 0 or tmp_path is None:
            return True
        first = min(w.start for w in inside_en)
        last = max(w.end for w in inside_en)
        a = max(0.0, first - 0.15)
        b = min(total, max(last, first + 0.20) + 0.15)
        if b - a < 0.30:
            center = (a + b) / 2.0
            a = max(0.0, min(a, center - 0.15))
            b = min(total, max(b, center + 0.15))
        if b - a < 0.12:
            return False
        raw = pcm[int(a * SAMPLE_RATE) * 2 : int(b * SAMPLE_RATE) * 2]
        if not raw:
            return False
        try:
            result = _transcribe_pcm(en_model, tmp_path, raw, None)
        except Exception:
            return False
        auto_words = self._absolute(
            _as_auto_en_words(result, "gap-en"), a, 0.0
        )
        nearby = [
            w
            for w in auto_words
            if w.end >= first - SUPPORT_TOLERANCE_SEC
            and w.start <= last + SUPPORT_TOLERANCE_SEC
        ]
        if not nearby:
            return False
        return _tokens_supported(joined, [w.text for w in nearby])

    # -- gap insertion ----------------------------------------------------
    def _gap_words(
        self,
        gap_start: float,
        gap_end: float,
        en_words: list[DualWord],
        fa_words: list[DualWord],
        baseline_source: str,
        baseline: list[DualWord],
        *,
        en_model: Any | None = None,
        pcm: bytes | None = None,
        total: float = 0.0,
        tmp_path: Path | None = None,
    ) -> list[DualWord]:
        inside_en = [
            w
            for w in en_words
            if w.end >= gap_start + 0.02
            and w.start <= gap_end - 0.02
            and w.start >= gap_start - 0.05
            and w.end <= gap_end + 0.05
        ]
        if inside_en and _is_substantial_en(inside_en):
            if self._verify_gap_english(inside_en, en_model, pcm, total, tmp_path):
                return [replace(w, source="gap-en") for w in inside_en]
        if baseline_source != "fa" and fa_words:
            inside_fa = []
            for w in fa_words:
                center = (w.start + w.end) / 2.0
                if not (center >= gap_start + 0.12 and center <= gap_end - 0.12):
                    continue
                # The fa pass has different (often earlier) timestamps than the
                # en-fa baseline.  Do not re-insert a fa word that is really the
                # same word already present at the edge of the gap.
                duplicate = False
                for b in baseline:
                    if b.start - 0.25 <= center <= b.end + 0.25:
                        duplicate = True
                        break
                if not duplicate:
                    inside_fa.append(w)
            if inside_fa:
                return [replace(w, source="gap-fa-fallback") for w in inside_fa]
        return []

    # -- crop refinement --------------------------------------------------
    def _refine_words(
        self,
        words: list[DualWord],
        pcm: bytes,
        total: float,
        en_model: Any,
        tmp_path: Path,
        replacements: list[dict[str, Any]],
        debug: bool,
        *,
        en_words: list[DualWord] | None = None,
    ) -> list[DualWord]:
        out: list[DualWord] = []
        i = 0
        while i < len(words):
            word = words[i]
            # Pair pass first: two adjacent Persian words -> two-word English phrase.
            if i + 1 < len(words):
                nxt = words[i + 1]
                pair = self._try_pair(
                    word, nxt, pcm, total, en_model, tmp_path, en_words=en_words
                )
                if pair is not None:
                    merged, score, detail = pair
                    out.append(merged)
                    replacements.append(detail)
                    i += 2
                    continue
            if self._eligible(word):
                repl = self._try_word(
                    word, pcm, total, en_model, tmp_path, en_words=en_words
                )
                if repl is not None:
                    new_word, score, detail = repl
                    out.append(new_word)
                    replacements.append(detail)
                    i += 1
                    continue
            out.append(word)
            i += 1
        return out

    def _eligible(self, word: DualWord) -> bool:
        if word.source == "gap-en":
            return False
        if not has_base_script(word.text):
            return False
        if _has_latin(word.text):
            return False
        core = _core(word.text)
        if not core or self._is_stopword(core):
            return False
        return len(skeleton(base_phone(core))) >= MIN_SKELETON

    def _is_stopword(self, core: str) -> bool:
        lang = self.base_language
        if lang in ("fa", "ar") or has_persian(core):
            if lang == "ar":
                return core in ARABIC_STOPWORDS
            return core in FA_STOPWORDS
        if len(lang) == 2 and lang in ("ru", "uk", "be", "bg", "sr", "mk"):
            return core.lower() in RUSSIAN_STOPWORDS
        return False

    def _strategies(self) -> Iterable[tuple[float, float]]:
        # (padding seconds, leading/trailing silence seconds)
        return ((0.05, 0.0), (0.20, 0.0), (0.12, 0.20))

    def _crop(
        self,
        pcm: bytes,
        total: float,
        start: float,
        end: float,
        pad: float,
        silence: float,
    ) -> tuple[bytes, float, float] | None:
        a = max(0.0, start - pad)
        b = min(total, max(end, start + 0.12) + pad)
        if b - a < 0.12:
            return None
        raw = pcm[int(a * SAMPLE_RATE) * 2 : int(b * SAMPLE_RATE) * 2]
        if not raw:
            return None
        if silence > 0:
            pad_pcm = b"\x00\x00" * int(silence * SAMPLE_RATE)
            raw = pad_pcm + raw + pad_pcm
        return raw, a, b

    def _transcribe_crop(self, en_model: Any, tmp_path: Path, pcm: bytes) -> list[DualWord]:
        res = _transcribe_pcm(en_model, tmp_path, pcm, ["en"])
        return _as_dual_words(res, "crop-en")

    def _transcribe_crop_auto(
        self, en_model: Any, tmp_path: Path, pcm: bytes
    ) -> list[DualWord]:
        """Auto-language crop check: Persian crops are not forced to English."""
        res = _transcribe_pcm(en_model, tmp_path, pcm, None)
        return _as_auto_en_words(res, "crop-en")

    def _try_word(
        self,
        word: DualWord,
        pcm: bytes,
        total: float,
        en_model: Any,
        tmp_path: Path,
        *,
        en_words: list[DualWord] | None = None,
    ) -> tuple[DualWord, float, dict[str, Any]] | None:
        if en_words is not None and not _nearby_en_words(
            word.start, word.end, en_words
        ):
            return None
        core = _core(word.text)
        best_choice: tuple[str, float, float, float] | None = None
        for pad, silence in self._strategies():
            crop = self._crop(pcm, total, word.start, word.end, pad, silence)
            if crop is None:
                continue
            raw, crop_start, crop_end = crop
            try:
                cands = self._transcribe_crop_auto(en_model, tmp_path, raw)
            except Exception:
                continue
            best = self._pick_candidate(core, word.start, word.end, cands, crop_start, silence)
            if best is None:
                continue
            text, score, seq = best
            if score < self.threshold:
                continue
            if en_words is not None and not _english_supported(
                text, word.start, word.end, en_words
            ):
                continue
            if best_choice is None or score > best_choice[1]:
                best_choice = (text, score, pad, silence)
            if score >= 0.85:
                break
        if best_choice is None:
            return None
        text, score, pad, silence = best_choice
        new_text = _apply_punct(text, word.text)
        new_word = replace(
            word,
            text=new_text,
            source=f"crop-en:{score:.2f}:pad={pad}:sil={silence}",
            score=score,
        )
        detail = {
            "original": word.text,
            "replacement": new_text,
            "start": round(word.start, 3),
            "end": round(word.end, 3),
            "score": score,
            "pad": pad,
            "silence": silence,
            "source": "single",
        }
        return new_word, score, detail

    def _try_pair(
        self,
        first: DualWord,
        second: DualWord,
        pcm: bytes,
        total: float,
        en_model: Any,
        tmp_path: Path,
        *,
        en_words: list[DualWord] | None = None,
    ) -> tuple[DualWord, float, dict[str, Any]] | None:
        if first.source == "gap-en" or second.source == "gap-en":
            return None
        if en_words is not None and not _nearby_en_words(
            first.start, second.end, en_words
        ):
            return None
        if not (has_base_script(first.text) and has_base_script(second.text)):
            return None
        if _has_latin(first.text) or _has_latin(second.text):
            return None
        c1, c2 = _core(first.text), _core(second.text)
        if not c1 or not c2 or self._is_stopword(c1) or self._is_stopword(c2):
            return None
        p1, p2 = base_phone(c1), base_phone(c2)
        if len(skeleton(p1)) < 1 or len(skeleton(p2)) < 3:
            return None
        if len(skeleton(p1 + p2)) < 5:
            return None
        if second.start < first.end - 0.25:
            return None
        best_choice: tuple[str, float, float, float] | None = None
        for pad, silence in self._strategies():
            a = max(0.0, first.start - pad)
            b = min(total, max(second.end, second.start + 0.12) + pad)
            if b - a < 0.25:
                continue
            raw = pcm[int(a * SAMPLE_RATE) * 2 : int(b * SAMPLE_RATE) * 2]
            if not raw:
                continue
            if silence > 0:
                pad_pcm = b"\x00\x00" * int(silence * SAMPLE_RATE)
                raw = pad_pcm + raw + pad_pcm
            try:
                cands = self._transcribe_crop_auto(en_model, tmp_path, raw)
            except Exception:
                continue
            best_pair = self._pick_pair(c1, c2, first.start, second.end, cands, a, silence)
            if best_pair is None:
                continue
            text, score, seq = best_pair
            if score < self.pair_threshold:
                continue
            if en_words is not None and not _english_supported(
                text, first.start, second.end, en_words
            ):
                continue
            if best_choice is None or score > best_choice[1]:
                best_choice = (text, score, pad, silence)
            if score >= 0.85:
                break
        if best_choice is None:
            return None
        text, score, pad, silence = best_choice
        new_text = _apply_punct(text, second.text)
        merged = replace(
            first,
            text=new_text,
            end=max(second.end, first.end),
            source=f"pair-en:{score:.2f}:pad={pad}:sil={silence}",
            score=score,
        )
        detail = {
            "original": f"{first.text} {second.text}",
            "replacement": new_text,
            "start": round(first.start, 3),
            "end": round(second.end, 3),
            "score": score,
            "pad": pad,
            "silence": silence,
            "source": "pair",
        }
        return merged, score, detail

    def _absolute(self, words: list[DualWord], crop_start: float, silence: float) -> list[DualWord]:
        out = []
        offset = crop_start - silence
        for w in words:
            start = max(0.0, w.start - silence + crop_start)
            end = max(start, w.end - silence + crop_start)
            out.append(replace(w, start=start, end=end))
        return out

    def _pick_candidate(
        self,
        core: str,
        target_start: float,
        target_end: float,
        raw_words: list[DualWord],
        crop_start: float,
        silence: float,
    ) -> tuple[str, float, list[DualWord]] | None:
        words = self._absolute(raw_words, crop_start, silence)
        if not words:
            return None
        target_end = max(target_end, target_start + 0.10)
        overlapping = [
            idx
            for idx, w in enumerate(words)
            if w.end >= target_start - 0.12 and w.start <= target_end + 0.14
        ]
        if not overlapping:
            return None
        best: tuple[str, float, list[DualWord]] | None = None
        first_idx, last_idx = min(overlapping), max(overlapping)
        for start_i in range(first_idx, last_idx + 1):
            for end_i in range(start_i, min(last_idx, start_i + 2) + 1):
                seq = words[start_i : end_i + 1]
                if not seq:
                    continue
                text = " ".join(w.text for w in seq)
                if not _has_latin(text):
                    continue
                letters = re.sub(r"[^A-Za-z]", "", text)
                if len(letters) < 2:
                    continue
                if all(_core(w.text).lower() in {"a", "i", "the", "an", "to", "of", "in", "on", "and", "or", "is", "it"} for w in seq):
                    continue
                ts = min(w.start for w in seq)
                te = max(w.end for w in seq)
                if te < target_start - 0.12 or ts > target_end + 0.14:
                    continue
                if ts < target_start - 0.30 or te > target_end + 0.32:
                    continue
                score = (
                    similarity(core, text)
                    - 0.03 * max(0, len(seq) - 1)
                    - lexicon_penalty(text)
                )
                score = round(score, 4)
                if best is None or score > best[1]:
                    best = (text, score, seq)
        return best

    def _pick_pair(
        self,
        first_core: str,
        second_core: str,
        target_start: float,
        target_end: float,
        raw_words: list[DualWord],
        crop_start: float,
        silence: float,
    ) -> tuple[str, float, list[DualWord]] | None:
        words = self._absolute(raw_words, crop_start, silence)
        if len(words) < 2:
            return None
        overlapping = [
            idx
            for idx, w in enumerate(words)
            if w.end >= target_start - 0.15 and w.start <= target_end + 0.15
        ]
        if not overlapping:
            return None
        first_idx, last_idx = min(overlapping), max(overlapping)
        best: tuple[str, float, list[DualWord]] | None = None
        for start_i in range(first_idx, last_idx):
            for end_i in range(start_i + 1, min(last_idx, start_i + 1) + 1):
                seq = words[start_i : end_i + 1]
                if len(seq) != 2:
                    continue
                if not all(_has_latin(w.text) for w in seq):
                    continue
                if any(len(re.sub(r"[^A-Za-z]", "", w.text)) < 2 for w in seq):
                    continue
                if _core(seq[0].text).lower() in {
                    "a", "an", "the", "about", "of", "in", "on", "at", "to",
                    "for", "and", "or", "is", "it", "this", "that", "with",
                    "from", "by", "but", "so", "well",
                }:
                    continue
                s1 = similarity(first_core, seq[0].text)
                s2 = similarity(second_core, seq[1].text)
                combined = similarity(first_core + " " + second_core, " ".join(w.text for w in seq))
                joined = " ".join(w.text for w in seq)
                penalty = lexicon_penalty(joined)
                s1 = max(0.0, s1 - penalty)
                s2 = max(0.0, s2 - penalty)
                combined = max(0.0, combined - penalty)
                if s1 < 0.42 or s2 < 0.60:
                    continue
                score = round(0.5 * combined + 0.25 * s1 + 0.25 * s2, 4)
                if best is None or score > best[1]:
                    best = (
                        " ".join(w.text for w in seq),
                        score,
                        seq,
                    )
        return best


def _result_text_from_words(words: list[DualWord]) -> str:
    parts: list[str] = []
    for i, w in enumerate(words):
        if i and not w.join:
            parts.append(" ")
        parts.append(w.text)
    return re.sub(r"[ \t]+", " ", "".join(parts)).strip()


def _words_to_text(words: list[DualWord]) -> str:
    return _result_text_from_words(words)
