import pytest

from bankmate.language import cut_at_foreign_script, detect, has_foreign_script, matches_language


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Привет как дела", "ru"),
        ("Привет! как дела?", "ru"),
        ("Какой лимит снятия наличных по карте Gold?", "ru"),
        ("Что такое KYC?", "ru"),
        ("Сәлем! Қалайсың?", "kk"),
        ("Gold картасы бойынша лимит қандай?", "kk"),
        ("Сен кімсің және не істей аласың", "kk"),
        ("Салем калайсын", "kk"),  # казахский на русской раскладке
        ("Спасибо", "ru"),
        ("Hello", "en"),
        ("Hi, how are you?", "en"),
        ("What is the liquidity coverage ratio?", "en"),
        ("ok", "en"),
        ("LCR?", "en"),
        ("???", "ru"),  # нет букв — язык по умолчанию
        ("你好", None),
        ("مرحبا كيف حالك", None),
        ("Hallo, wie geht es dir heute?", None),
        ("Hallo, wie geht's?", None),
        ("Thanks a lot", "en"),
        ("Is LCR mandatory?", "en"),
        ("Bonjour, comment allez-vous aujourd'hui?", None),
        ("Привіт, як справи? Що ти вмієш робити?", None),  # украинский
    ],
)
def test_detect(text, expected):
    assert detect(text) == expected


def test_foreign_script_detection():
    assert has_foreign_script("Хорошо,谢谢")
    assert has_foreign_script("Хорошо，")  # полноширинная запятая
    assert not has_foreign_script("Лимит 1 000 000 ₸ [1], LCR ≥ 100% 👍")
    assert not has_foreign_script("Қазақстан Ұлттық Банкі")


def test_cut_at_foreign_script():
    assert cut_at_foreign_script("Привет! Хорошо,谢谢！你好") == "Привет! Хорошо,"
    assert cut_at_foreign_script("Всё чисто") == "Всё чисто"


def test_matches_language():
    assert matches_language("Минимальный уровень LCR по Basel III составляет 100% [1].", "ru")
    assert not matches_language("The minimum LCR under Basel III is 100 percent of outflows.", "ru")
    assert matches_language("The minimum LCR under Basel III is 100% [1].", "en")
    assert not matches_language("Привет, 谢谢", "ru")
    assert matches_language("OK", "ru")  # слишком коротко, чтобы судить


def test_matches_language_distinguishes_kazakh_and_russian():
    ru = "К сожалению, в загруженных документах нет информации о ежедневных лимитах на снятие наличных."
    kk = "Gold картасы бойынша тәуліктік қолма-қол ақша алу лимиті 1 000 000 теңге құрайды [1]."
    assert not matches_language(ru, "kk")
    assert matches_language(ru, "ru")
    assert matches_language(kk, "kk")
    assert not matches_language(kk, "ru")


def test_matches_language_rejects_other_latin_language_for_english():
    de = "Hallo! Ich hoffe, es geht dir gut. Wie kann ich dir heute helfen?"
    assert not matches_language(de, "en")
    assert matches_language("Hello! I hope you are doing well. How can I help you today?", "en")
