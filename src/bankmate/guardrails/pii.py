"""Маскирование персональных данных (PII) перед отправкой текста в LLM.

Обратимое (псевдонимизация): «карта 4400 4301 2345 6782» → «карта [CARD_1]», а в ответе
модели метка заменяется обратно — сотрудник видит реальные данные, модель их не видит
никогда. Для логов — необратимое: «[CARD]».

Номера карт, ИИН и IBAN проверяются по контрольной сумме (Луна, алгоритм ИИН, mod-97),
поэтому суммы, id клиентов и прочие числа не маскируются по ошибке.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field


def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def iin_ok(iin: str) -> bool:
    """Контрольный разряд ИИН/БИН Казахстана (12 цифр)."""
    if len(iin) != 12 or not iin.isdigit():
        return False
    d = [int(c) for c in iin]
    check = sum(d[i] * (i + 1) for i in range(11)) % 11
    if check == 10:
        weights = [3, 4, 5, 6, 7, 8, 9, 10, 11, 1, 2]
        check = sum(d[i] * weights[i] for i in range(11)) % 11
        if check == 10:
            return False
    return check == d[11]


def iban_ok(iban: str) -> bool:
    s = iban.replace(" ", "").upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", s):
        return False
    rearranged = s[4:] + s[:4]
    return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1


@dataclass(frozen=True)
class Detector:
    kind: str
    pattern: re.Pattern
    valid: Callable[[str], bool] = lambda _: True


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


# Порядок важен: при пересечении побеждает детектор выше (IBAN содержит цифры карты и т.п.)
def _card_ok(s: str) -> bool:
    return 13 <= len(_digits(s)) <= 19 and luhn_ok(_digits(s))


IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")
CARD_RE = re.compile(r"(?<![\d-])\d{4}(?:[ -]?\d{4}){2}[ -]?\d{1,7}(?![\d-])")

DETECTORS = [
    Detector("IBAN", IBAN_RE, iban_ok),
    Detector("CARD", CARD_RE, _card_ok),
    Detector("IIN", re.compile(r"(?<!\d)\d{12}(?!\d)"), iin_ok),
    Detector("PHONE", re.compile(
        r"(?<![\w+])(?:\+7|8)[ \-(]*\d{3}[ \-)]*\d{3}[ -]?\d{2}[ -]?\d{2}(?!\d)")),
    Detector("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b")),
]

PLACEHOLDER = re.compile(r"\[(IBAN|CARD|IIN|PHONE|EMAIL)_(\d+)\]")


def find(text: str) -> list[tuple[int, int, str]]:
    """Непересекающиеся найденные PII: (начало, конец, тип)."""
    spans: list[tuple[int, int, str]] = []
    for det in DETECTORS:
        for m in det.pattern.finditer(text):
            s, e = m.span()
            if det.valid(m.group()) and not any(s < e2 and s2 < e for s2, e2, _ in spans):
                spans.append((s, e, det.kind))
    return sorted(spans)


@dataclass
class Vault:
    """Соответствие «метка ↔ значение» в рамках одного вызова модели."""

    by_value: dict[str, str] = field(default_factory=dict)
    by_label: dict[str, str] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)

    def label(self, kind: str, value: str) -> str:
        if value not in self.by_value:
            n = self.counters[kind] = self.counters.get(kind, 0) + 1
            lbl = f"[{kind}_{n}]"
            self.by_value[value], self.by_label[lbl] = lbl, value
        return self.by_value[value]

    def mask(self, text: str) -> str:
        out, pos = [], 0
        for s, e, kind in find(text):
            out += [text[pos:s], self.label(kind, text[s:e])]
            pos = e
        out.append(text[pos:])
        return "".join(out)

    def unmask(self, text: str) -> str:
        return PLACEHOLDER.sub(lambda m: self.by_label.get(m.group(), m.group()), text)


def redact(text: str) -> str:
    """Необратимо — для логов: «[CARD]», «[IIN]»."""
    out, pos = [], 0
    for s, e, kind in find(text):
        out += [text[pos:s], f"[{kind}]"]
        pos = e
    out.append(text[pos:])
    return "".join(out)


class StreamUnmasker:
    """Восстановление меток в потоке токенов: «[CA» + «RD_1]» приходят разными кусками,
    поэтому хвост, похожий на начало метки, придерживаем до следующего токена."""

    _PARTIAL = re.compile(r"\[[A-Z]{0,5}(?:_\d*)?$")

    def __init__(self, vault: Vault):
        self.vault = vault
        self.buffer = ""

    def feed(self, token: str) -> str:
        self.buffer += token
        m = self._PARTIAL.search(self.buffer)
        cut = m.start() if m else len(self.buffer)
        ready, self.buffer = self.buffer[:cut], self.buffer[cut:]
        return self.vault.unmask(ready)

    def flush(self) -> str:
        ready, self.buffer = self.buffer, ""
        return self.vault.unmask(ready)
