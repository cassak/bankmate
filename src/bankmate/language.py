"""Языковая политика BankMate: только казахский, русский и английский.

- detect()          — язык вопроса пользователя (kk / ru / en) или None, если язык не поддерживается.
- has_foreign_script() / matches_language() — проверка ответа модели: Qwen и другие
  мультиязычные модели иногда «съезжают» на китайский посреди ответа.
"""

import re
import unicodedata
from functools import lru_cache
from typing import Literal

from lingua import Language, LanguageDetectorBuilder

Lang = Literal["kk", "ru", "en"]
SUPPORTED: tuple[Lang, ...] = ("kk", "ru", "en")
DEFAULT_LANG: Lang = "ru"

# «і» не включена: она есть и в украинском/белорусском
_KAZAKH_LETTERS = set("әғқңөұүһӘҒҚҢӨҰҮҺ")

# Кандидаты для детектора: поддерживаемые языки + похожие на них, чтобы отличать
# «чужой» язык от своего (украинский ≠ русский, немецкий ≠ английский).
_CYRILLIC = {
    Language.RUSSIAN: "ru",
    Language.KAZAKH: "kk",
    Language.UKRAINIAN: None,
    Language.BELARUSIAN: None,
    Language.BULGARIAN: None,
    Language.SERBIAN: None,
    Language.MACEDONIAN: None,
    Language.MONGOLIAN: None,
}
_LATIN = {
    Language.ENGLISH: "en",
    Language.GERMAN: None,
    Language.FRENCH: None,
    Language.SPANISH: None,
    Language.ITALIAN: None,
    Language.PORTUGUESE: None,
    Language.TURKISH: None,
    Language.POLISH: None,
    Language.DUTCH: None,
}
# Чужой язык признаём только при уверенной классификации, иначе — «свой» по алфавиту:
# короткие реплики («ok», «Hello», «KYC?») детектор определяет ненадёжно.
_FOREIGN_MIN_CONFIDENCE = 0.5
_NATIVE_MAX_CONFIDENCE = 0.15
_MIN_LETTERS = 8
_MIN_CYRILLIC_WORD = 3


@lru_cache
def _detector(alphabet: str):
    langs = _CYRILLIC if alphabet == "cyrillic" else _LATIN
    return LanguageDetectorBuilder.from_languages(*langs).with_preloaded_language_models().build()


def _script(ch: str) -> str:
    if not ch.isalpha():
        return "other"
    name = unicodedata.name(ch, "")
    if name.startswith("CYRILLIC"):
        return "cyrillic"
    if name.startswith("LATIN"):
        return "latin"
    return "foreign"


def _counts(text: str) -> dict[str, int]:
    counts = {"cyrillic": 0, "latin": 0, "foreign": 0}
    for ch in text:
        s = _script(ch)
        if s != "other":
            counts[s] += 1
    return counts


def detect(text: str) -> Lang | None:
    """Язык реплики: "kk" | "ru" | "en", None — неподдерживаемый язык.

    Если букв нет вовсе («?», «123») — возвращает язык по умолчанию.
    """
    c = _counts(text)
    letters = sum(c.values())
    if letters == 0:
        return DEFAULT_LANG
    if c["foreign"] > letters / 2:
        return None
    if _KAZAKH_LETTERS & set(text):
        return "kk"

    # Русские и казахские вопросы о банке полны латиницы (LCR, Basel III, KYC, Gold),
    # поэтому хватает одного кириллического слова, чтобы считать текст кириллическим
    is_cyrillic = c["cyrillic"] >= _MIN_CYRILLIC_WORD or c["cyrillic"] >= c["latin"]
    alphabet = "cyrillic" if is_cyrillic else "latin"
    mapping = _CYRILLIC if alphabet == "cyrillic" else _LATIN
    native: Lang = "ru" if alphabet == "cyrillic" else "en"

    values = _detector(alphabet).compute_language_confidence_values(text)
    top = values[0]
    code = mapping[top.language]
    if code is not None:
        return code
    native_conf = max((v.value for v in values if mapping[v.language] is not None), default=0.0)
    is_foreign = (
        top.value >= _FOREIGN_MIN_CONFIDENCE
        and native_conf < _NATIVE_MAX_CONFIDENCE
        and letters >= _MIN_LETTERS
    )
    return None if is_foreign else native


_LANGUAGE_REQUEST = re.compile(
    r"(перев[её]д|переведи|на (английск|русск|казахск)|по-(английски|русски|казахски)|"
    r"translat|in (english|russian|kazakh)|"
    r"аудар|ағылшынша|орысша|қазақша|ағылшын тілінде|орыс тілінде|қазақ тілінде)",
    re.IGNORECASE,
)


def asks_for_language(text: str) -> bool:
    """Пользователь явно просит ответ на определённом языке («переведи», «in English»)."""
    return bool(_LANGUAGE_REQUEST.search(text))


# ---------- проверка ответа ----------

# Полноширинная и CJK-пунктуация (，！？。) — признак китайского текста, хотя это не буквы
_FOREIGN_PUNCT = [(0x3000, 0x303F), (0xFF00, 0xFFEF)]


def has_foreign_script(text: str) -> bool:
    for ch in text:
        if _script(ch) == "foreign" or any(a <= ord(ch) <= b for a, b in _FOREIGN_PUNCT):
            return True
    return False


def cut_at_foreign_script(text: str) -> str:
    """Отрезает ответ с первого символа чужой письменности (последний рубеж защиты)."""
    for i, ch in enumerate(text):
        if has_foreign_script(ch):
            return text[:i].rstrip()
    return text


_MIN_LETTERS_FOR_DETECTION = 40


def matches_language(text: str, lang: Lang) -> bool:
    """Ответ написан в алфавите нужного языка (термины вроде «LCR», «Basel III» допустимы)."""
    if has_foreign_script(text):
        return False
    c = _counts(text)
    letters = c["cyrillic"] + c["latin"]
    if letters < 20:  # слишком короткий ответ — не о чем судить
        return True
    # В ru/kk-ответах допустимо много латиницы (south Moravia, LCR, Basel III),
    # в английском ответе кириллицы почти быть не должно
    cyrillic_share = c["cyrillic"] / letters
    if lang == "en" and cyrillic_share > 0.2:
        return False
    if lang in ("ru", "kk") and cyrillic_share < 0.25:
        return False
    # Алфавита мало: казахский и русский — оба на кириллице, немецкий и английский — на латинице.
    # На длинном тексте детектор надёжен, поэтому сверяем сам язык.
    if letters >= _MIN_LETTERS_FOR_DETECTION:
        return detect(text) == lang
    return True


INSTRUCTIONS: dict[Lang, str] = {
    "ru": "Отвечай только на русском языке.",
    "kk": "Жауапты тек қазақ тілінде бер.",
    "en": "Answer only in English.",
}

STRICT_INSTRUCTIONS: dict[Lang, str] = {
    "ru": "ВАЖНО: весь ответ — строго на русском языке. Китайские иероглифы и другие языки запрещены.",
    "kk": "МАҢЫЗДЫ: бүкіл жауап тек қазақ тілінде болуы керек. Қытай иероглифтері мен басқа тілдерге тыйым салынады.",
    "en": "IMPORTANT: the whole answer must be in English only. Chinese characters and other languages are forbidden.",
}

UNSUPPORTED_MESSAGE = (
    "Кешіріңіз, мен тек қазақ, орыс және ағылшын тілдерінде жауап беремін.\n"
    "Извините, я отвечаю только на казахском, русском и английском языках.\n"
    "Sorry, I can only answer in Kazakh, Russian and English."
)
