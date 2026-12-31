"""Work finished in another chat is found in any language (notifier issue 2174)."""

import random
import sys
import time

import pytest

from test_pulse import DAY, _open, _row
from test_pulse_followup import CHAT, check_now, commitment, followup, live, llm_saying  # noqa: F401 - live is a fixture

evidence = sys.modules["conduit_push.pulse_evidence"]
memory = sys.modules["conduit_push.pulse_memory"]

# What is said about anything in each language, what was promised, and where it was done.
CHATS = {
    "Indonesian": ("yang sudah dan di chat ini untuk dengan saya akan bisa juga tidak ada pada dari itu kalau lebih nanti", " ",
                   "Saya akan memeriksa ulang kontak dan lokasi yang ada di chat ini setelah pencarian baru",
                   "Kontak dan lokasi sudah diperiksa ulang, semua cocok."),
    "German": ("und der die das ist nicht ich habe mit für auf ein eine noch wird werden kann auch dann aber", " ",
               "Ich werde die Rechnung für den Klempner prüfen und dann noch eine Überweisung machen",
               "Die Rechnung vom Klempner ist geprüft, Überweisung erledigt."),
    "Russian": ("это что как для уже или если когда чтобы только было можно нужно теперь тоже потом сейчас очень", " ",
                "Нужно потом проверить договор аренды, когда это будет можно", "Договор аренды проверен, всё в порядке."),
    "Arabic": ("هذا التي على إلى كان مع عن لكن بعد قبل هناك كل عند يمكن سوف أيضا الآن ثم", " ",
               "سوف أراجع فاتورة الكهرباء بعد هذا", "تمت مراجعة فاتورة الكهرباء ودفعها."),
    "Hindi": ("यह वह है और का की के में से को पर था नहीं भी तो हम आप क्या", " ",
              "मुझे बिजली का बिल जमा करना है और यह भी", "बिजली का बिल जमा हो गया।"),
    "Chinese": ("我们 可以 这个 已经 没有 现在 然后 还是 就是 什么 一下 知道 但是 因为 所以 如果", "",
                "我们现在可以再检查一下租房合同", "租房合同检查好了,没有问题。"),
    "Japanese": ("これ それ です ます した から ので でも ある いる こと もの ため よう", "",
                 "これから賃貸契約を確認します", "賃貸契約の確認が終わりました。"),
    "Korean": ("그리고 있는 하는 그래서 하지만 지금 정말 이것은 있어요 합니다 해서 우리 조금 많이", " ",
               "지금 임대차 계약서를 확인해서 정리합니다", "임대차 계약서 확인이 끝났습니다."),
    "Thai": ("ที่ และ ของ เป็น ได้ ใน มี ไม่ จะ ให้ กับ แล้ว นี้ ว่า", "",
             "จะตรวจสัญญาเช่าให้แล้ว", "ตรวจสัญญาเช่าเรียบร้อย"),
}


def chatter(words, joined, count):
    """Messages about nothing in particular, the same ones each time."""
    rnd = random.Random(7)
    return [joined.join(rnd.choices(words.split(), k=rnd.randint(12, 40))) for _ in range(count)]


@pytest.mark.parametrize("language", CHATS)
def test_a_check_reads_where_the_work_was_done(live, language):
    words, joined, promised, done = CHATS[language]
    commitment(live, promised, words=promised, said_at=time.time() - 2 * 86400)
    live.db.session("other", title="Other", pinned=0)
    noise = chatter(words, joined, 200)
    for n, text in enumerate(noise[:50] + [done] + noise[50:]):  # the done message is far from the newest
        live.db.message("assistant", text, sid="other", at=time.time() - 3600 + n)
    llm = llm_saying(decision="done", why="it was done in another chat")
    check_now(live, llm, now=time.time() + followup.FIRST_CHECK_S + 1)
    section = llm.calls[0].split("## Later in other chats and cron runs, on the same subject\n", 1)[1]
    assert done in section


def rows(*texts):
    return [_row(n, "assistant", text, DAY + n) for n, text in enumerate(texts, 1)]


def test_common_words_alone_dont_put_a_message_on_the_subject():
    words, joined, promised, done = CHATS["Indonesian"]
    found = evidence.related(rows(*chatter(words, joined, 200), done), promised, after=0, budget=10 ** 9)
    assert [row["content"] for row in found] == [done]


def test_a_subject_most_messages_are_on_is_still_found():
    # A few chats, all about the lease: its words are common there, and still the subject.
    lease = [f"The garage lease is step {n} of renewing." for n in range(6)]
    assert len(evidence.related(rows(*lease), "The user will renew the garage lease.", after=0)) == 6
    assert evidence.closest(rows(lease[0]), "The user will renew the garage lease.", after=0) is not None


def test_a_rare_word_elsewhere_doesnt_hide_the_match():
    # One message about another renewal doesn't raise the bar for the lease's.
    said = [f"The garage lease, note {n}" for n in range(100)] + ["Renew my passport", "Garage lease signed"]
    found = evidence.related(rows(*said), "Renew garage lease", after=0)
    assert found[-1]["content"] == "Garage lease signed"


def test_an_ending_two_sentences_share_isnt_a_subject():
    assert evidence.closest(rows("결제를 취소했습니다"), "배포를 완료했습니다", after=0) is None
    assert evidence.closest(rows("予約しました"), "掃除しました", after=0) is None


def test_short_words_and_optional_vowel_marks_match():
    assert evidence.closest(rows("تم حل عطل بث"), "حل عطل بث", after=0) is not None
    assert evidence.closest(rows("تم دفع فاتورةِ الكهرباءِ"), "سأراجع فاتورة الكهرباء", after=0) is not None


@pytest.mark.parametrize("language", CHATS)
def test_memory_sees_the_item_another_chat_finished(language):
    words, joined, promised, done = CHATS[language]
    others = [_open(n, "commitment", text, text, chat="work2", at=DAY + n)
              for n, text in enumerate(chatter(words, joined, 60), 2)]
    item = _open(1, "commitment", promised, promised, chat="other")
    # The chunk holds small talk too, which shares its words with every other item.
    chunk = rows(*chatter(words, joined, 5), done)
    assert item in memory.candidates(others + [item], chunk, "work")


def test_accented_words_stay_whole():
    assert evidence.words("Le café décomposé: cafe\u0301") == {"café", "décomposé"}
    assert evidence.words("v3.12 don't foo.py check-in") == {"v3.12", "foo.py", "check-in"}  # English as before
