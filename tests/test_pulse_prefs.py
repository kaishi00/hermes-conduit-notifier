"""What Pulse learns from what the user does with its cards (pulse_prefs)."""

import random

import pytest

from test_pulse import ROOT, _load

prefs = _load("conduit_push.pulse_prefs", ROOT / "pulse_prefs.py")

DAY = 86400.0
NOW = 500 * DAY


def signal(card, at, useful=0.0, *, what="thumb", weight=1.0, kind="interest", place="chat::x", band="undated",
           pushed=None):
    return {"card_id": card, "what": what, "at": at, "useful": useful, "weight": weight, "kind": kind,
            "place": place, "band": band, "pushed": pushed}


def history():
    """Someone who has used Pulse a while: four weeks of thumbs on other
    chats, four in five of them up."""
    kinds = ("promise", "commitment", "interest", "date", "follow-up")
    return [signal(1000 + n, NOW - (28 - n) * DAY, 0.0 if n % 5 == 0 else 1.0, kind=kinds[n % 5],
                   place=f"chat::other{n % 3}") for n in range(28)]


def liked():
    """A week of thumbs up on chat x, a while back."""
    return [signal(n, NOW - (20 - n) * DAY, 1.0) for n in range(1, 8)]


def downs(count, start=100):
    """Thumbs down on chat x, one a day up to now."""
    return [signal(start + n, NOW - (count - 1 - n) * DAY) for n in range(count)]


def surfaces(learned, value=3, *, kind="interest", place="chat::x", band="undated"):
    """Whether a pick with this value guess comes up."""
    return prefs.score(learned, prefs.attributes(kind, place, band), value=value) >= prefs.SURFACE_AT


def learn(rows):
    return prefs.learn(rows, NOW)


def test_with_nothing_learned_the_models_picks_come_up_as_before():
    attrs = prefs.attributes("interest", "chat::x", "undated")
    assert prefs.learn([], NOW) is prefs.EMPTY and prefs.EMPTY.score(attrs) == 0
    assert prefs.score(prefs.EMPTY, attrs) == prefs.PICK >= prefs.SURFACE_AT
    assert prefs.score(prefs.EMPTY, attrs, picked=False) < prefs.SURFACE_AT
    # A pick is pushed at the balanced nudge, as every report item was; a gentle one waits for what's due soon.
    assert prefs.level(prefs.PICK, "undated") == "push"
    assert prefs.level(prefs.PICK, "undated", nudge="gentle") == "screen"
    assert prefs.level(prefs.PICK, "soon", nudge="gentle") == "push"


def test_a_card_is_a_thumb_and_the_stronger_of_do_it_and_done():
    rows = [signal(1, NOW, 0.0), signal(1, NOW, 1.0, what="act", weight=prefs.ACT_DONE),
            signal(1, NOW, 1.0, what="done", weight=prefs.DONE_WEIGHT),
            signal(2, NOW, 1.0, what="act", weight=prefs.ACT_OPENED),
            signal(3, NOW, 1.0, what="act", weight=0.0)]
    assert sorted((vote.useful, vote.weight) for vote in prefs.votes(rows)) == [
        (0.0, 1.0), (prefs.ACT_OPENED, prefs.ACT_OPENED), (prefs.ACT_DONE, prefs.ACT_DONE)]


def test_one_thumbs_down_on_a_chat_is_mild_and_three_in_a_row_stop_its_routine_picks():
    for count in (1, 2, 3):
        assert surfaces(learn(history() + downs(count))) == (count < 3), count
    assert surfaces(learn(history() + downs(3)), 4)  # what the model rates higher still comes up
    # What's learned about one chat hardly touches another.
    assert surfaces(learn(history() + downs(3)), place="chat::y")


def test_a_change_of_heart_about_a_chat_shows_within_three_votes_and_a_thumbs_up_undoes_it():
    assert surfaces(learn(history() + liked() + downs(1)))  # one down on a chat they like changes little
    assert not surfaces(learn(history() + liked() + downs(3)))
    assert surfaces(learn(history() + liked() + downs(3) + [signal(200, NOW + 1, 1.0)]))


def test_the_last_votes_count_again_only_once_a_chat_has_older_ones():
    first = learn([signal(1, NOW - DAY), signal(2, NOW)])
    assert first.short.weights == first.long.weights  # nothing older to outweigh
    key = ("place", "chat::x")
    turned = learn([signal(3, NOW - 3 * DAY, 1.0), signal(4, NOW - 2 * DAY, 1.0), signal(1, NOW - DAY),
                    signal(2, NOW)])
    assert turned.short.weights[key] < turned.long.weights[key] < 0


def test_a_change_of_heart_fades_over_weeks_and_old_votes_go():
    weeks = 90 * DAY
    later = prefs.learn(history() + liked() + downs(3), NOW + weeks)
    assert surfaces(later)
    attrs = prefs.attributes("interest", "chat::x", "undated")
    assert learn([signal(1, NOW - DAY)]).score(attrs) < learn([signal(1, NOW - 120 * DAY)]).score(attrs) < 0
    assert learn([signal(1, NOW - prefs.KEEP_S - 1)]) is prefs.EMPTY


def test_a_kind_learns_across_chats():
    rows = history() + [signal(n, NOW - n * 3600, kind="watch", place=f"chat::c{n}") for n in range(1, 7)]
    learned = learn(rows)
    assert learned.score(prefs.attributes("watch", "chat::new", "undated")) < \
        learned.score(prefs.attributes("date", "chat::new", "undated"))


def test_the_model_is_a_function_of_the_signals_alone():
    rows = history() + liked() + downs(3)
    shuffled = rows[:]
    random.Random(7).shuffle(shuffled)
    attrs = prefs.attributes("interest", "chat::x", "undated")
    assert learn(shuffled).score(attrs) == pytest.approx(learn(rows).score(attrs))


def test_a_push_acted_on_within_the_hour_makes_its_kind_louder():
    pushed = NOW - 2 * 3600
    rows = [signal(1, pushed + 600, 1.0, what="act", weight=prefs.ACT_OPENED, pushed=pushed),
            signal(2, pushed + 2 * 3600, 1.0, what="done", weight=prefs.DONE_WEIGHT, pushed=pushed),  # too late
            signal(3, pushed + 60, 1.0, what="act", weight=prefs.ACT_OPENED, kind="date"),  # never pushed
            signal(4, pushed - 60, 1.0, what="act", weight=prefs.ACT_OPENED, kind="date", pushed=pushed)]  # before it
    learned = learn(rows)
    assert learned.loudness("interest") == pytest.approx(prefs.QUICK_STEP * 0.5 ** ((NOW - pushed - 600) / prefs.LONG_S))
    assert learned.loudness("date") == 0
    many = [signal(n, pushed + 60, 1.0, what="act", weight=prefs.ACT_OPENED, pushed=pushed) for n in range(10)]
    assert learn(many).loudness("interest") == prefs.QUICK_MAX


def test_what_scores_under_the_bar_stays_out_however_soon_and_a_floor_comes_up_anyway():
    assert prefs.level(0.0, "undated") == "off" and prefs.level(0.0, "undated", lowest="brief") == "brief"
    assert prefs.level(prefs.SURFACE_AT - 0.01, "overdue", loud=prefs.QUICK_MAX) == "off"
    assert prefs.level(0.0, "undated", floor=True) == "screen"
    assert prefs.level(1.0, "soon", floor=True) == "push"
    # A ceiling: what the user set is the loudest it gets.
    assert prefs.quieter("push", "screen") == "screen" and prefs.quieter("screen", "push") == "screen"
    assert prefs.quieter("brief", "off") == "off" and prefs.quieter("push", "unknown") == "push"


def test_bands_and_places():
    assert [prefs.band(at, NOW) for at in (None, NOW - 1, NOW + 3600, NOW + 12 * 3600, NOW + 2 * DAY,
                                          NOW + 5 * DAY)] == ["undated", "overdue", "soon", "today", "days", "later"]
    assert prefs.band(NOW + 12 * 3600, NOW, pace=0.25) == "soon"  # "too late": counted as due sooner
    assert [prefs.attributes("date", "", band)["timely"] for band in ("today", "days", "")] == ["yes", "no", ""]
    assert prefs.place("p", "c1") == "chat:p:c1" and prefs.place("", "", "work") == "area:work"
    assert prefs.place("", "", "", "calendar") == "source:calendar" and prefs.place("", "") == ""


def test_why_names_the_biggest_part_and_the_votes_behind_it():
    attrs = prefs.attributes("interest", "chat::x", "undated")
    factor = learn(history() + downs(3)).factor(attrs)
    assert (factor["scope"], factor["value"], factor["useful"], factor["votes"]) == ("place", "chat::x", 0.0, 3.0)
    assert factor["effect"] < 0
    assert prefs.factor_words(factor) == "less of things from that chat: useful 0 of 3 times"
    # A chat that follows its last votes says those, not the older ones it liked.
    changed = learn(history() + liked() + downs(3)).factor(attrs)
    assert (changed["scope"], changed["useful"], changed["votes"]) == ("place", 0.0, 3.0) and changed["effect"] < 0
    assert prefs.EMPTY.factor(attrs) is None
    assert prefs.factor_words({"scope": "kind", "value": "promise", "effect": 0.4, "useful": 5, "votes": 6}) == \
        "more of promise items: useful 5 of 6 times"
    # Timing too: thumbs down on what's due today, from all over, is about its timing.
    today = [signal(200 + n, NOW - n * DAY, band="today", kind=("promise", "date", "interest")[n % 3],
                    place=f"chat::t{n}") for n in range(6)]
    timely = learn(history() + today).factor(prefs.attributes("commitment", "chat::new", "today"))
    assert (timely["scope"], timely["value"], timely["votes"]) == ("timely", "yes", 6.0)
    assert prefs.factor_words(timely).startswith("less of things due within the day or overdue: useful")


def test_a_reset_forgets_what_was_learned_about_one_thing_until_then():
    attrs = prefs.attributes("interest", "chat::x", "undated")
    rows = history() + downs(3)
    assert not surfaces(learn(rows))
    # A chat's: the thumbs down on it go, what's learned elsewhere stays.
    chat = prefs.learn(rows, NOW, [("place", "chat::x", NOW)])
    assert surfaces(chat) and chat.score(attrs) == pytest.approx(learn(history()).score(attrs))
    # Votes after the reset count: two of the three came after this one.
    since = prefs.learn(rows, NOW, [("place", "chat::x", NOW - 1.5 * DAY)])
    assert since.score(attrs) == pytest.approx(learn(history() + downs(2, start=101)).score(attrs))
    # A kind's, from every chat.
    watch = prefs.attributes("watch", "chat::new", "undated")
    watched = history() + [signal(n, NOW - n * 3600, kind="watch", place=f"chat::c{n}") for n in range(1, 7)]
    assert prefs.learn(watched, NOW, [("kind", "watch", NOW)]).score(watch) == \
        pytest.approx(learn(history()).score(watch))
    # A timing's.
    today = [signal(200 + n, NOW - n * DAY, band="today", kind=("promise", "date", "interest")[n % 3],
                    place=f"chat::t{n}") for n in range(6)]
    soon = prefs.attributes("commitment", "chat::new", "today")
    assert learn(history() + today).factor(soon)["scope"] == "timely"
    assert prefs.learn(history() + today, NOW, [("timely", "yes", NOW)]).score(soon) == \
        pytest.approx(learn(history()).score(soon))
    # Everything, and a reset of nothing it knows changes nothing.
    assert prefs.learn(rows, NOW, [("everything", "", NOW)]) is prefs.EMPTY
    assert prefs.forget(rows, [("bogus", "x", NOW), ("place", "chat::y", NOW)]) == rows


def test_a_reset_of_a_kinds_loudness_forgets_the_pushes_acted_on_until_then_and_only_those():
    pushed = NOW - 2 * 3600
    rows = history() + [signal(n, pushed + 60 * n, 1.0, what="act", weight=prefs.ACT_OPENED, pushed=pushed)
                        for n in range(1, 4)]
    learned = learn(rows)
    assert learned.loudness("interest") > 0 and learned.pushes == {"interest": 3}
    attrs = prefs.attributes("interest", "chat::x", "undated")
    # The loudness from the first two goes; what the acts taught as votes stays.
    loud = prefs.learn(rows, NOW, [("loud", "interest", pushed + 120)])
    assert loud.pushes == {"interest": 1} and loud.loudness("interest") < learned.loudness("interest")
    assert loud.score(attrs) == pytest.approx(learned.score(attrs))
    assert prefs.learn(rows, NOW, [("loud", "date", NOW)]).loudness("interest") == learned.loudness("interest")
    # Forgetting the votes about the kind or its chat leaves its loudness: each is its own.
    for reset in (("kind", "interest", NOW), ("place", "chat::x", NOW)):
        kept = prefs.learn(rows, NOW, [reset])
        assert kept.loudness("interest") == learned.loudness("interest") and kept.pushes == {"interest": 3}
    alone = prefs.learn(rows[-3:], NOW, [("kind", "interest", NOW)])
    assert alone.votes == 0 and alone.loudness("interest") == learned.loudness("interest")
    # Everything forgets it too.
    assert prefs.learn(rows, NOW, [("everything", "", NOW)]) is prefs.EMPTY


def test_preferences_list_what_learning_holds_strongest_first():
    assert prefs.EMPTY.preferences() == []
    pushed = NOW - 2 * 3600
    learned = learn(history() + downs(3) + [signal(500, pushed + 60, 1.0, what="act", weight=prefs.ACT_OPENED,
                                                   kind="date", place="chat::y", pushed=pushed)])
    found = learned.preferences()
    votes = [entry for entry in found if entry["scope"] != prefs.LOUD]
    assert votes and all(abs(entry["effect"]) >= prefs.SHOWN_EFFECT for entry in votes)
    assert [abs(entry["effect"]) for entry in votes] == sorted((abs(entry["effect"]) for entry in votes), reverse=True)
    # The chat's says the votes behind it, as its Why? does.
    chat = next(entry for entry in votes if entry["value"] == "chat::x")
    factor = learned.factor(prefs.attributes("interest", "chat::x", "undated"))
    assert chat == {"scope": "place", "value": "chat::x", "effect": factor["effect"], "useful": 0.0, "votes": 3.0}
    # Loudness last, with the pushes that earned it.
    assert found[-1] == {"scope": prefs.LOUD, "value": "date", "effect": round(learned.loudness("date"), 2),
                         "pushes": 1}


def test_dones_in_a_row_are_clearing_the_screen_and_teach_nothing():
    lone = [signal(1, NOW - DAY, 1.0, what="done", weight=prefs.DONE_WEIGHT)]
    assert [(vote.useful, vote.weight) for vote in prefs.votes(lone)] == [(prefs.DONE_WEIGHT, prefs.DONE_WEIGHT)]
    run = [signal(10 + n, NOW - 60 + 3 * n, 1.0, what="done", weight=prefs.DONE_WEIGHT) for n in range(5)]
    assert prefs.clearing(run) == {10, 11, 12, 13, 14} and prefs.votes(run) == []
    # A Done in a run still lets the card's thumb and Do it count, and a lone one after the run counts.
    rows = run + [signal(10, NOW - 50, 1.0), signal(11, NOW - 40, 1.0, what="act", weight=prefs.ACT_SENT),
                  signal(20, NOW - 60 + 3 * 4 + prefs.CLEAR_GAP_S + 1, 1.0, what="done", weight=prefs.DONE_WEIGHT)]
    assert sorted((vote.useful, vote.weight) for vote in prefs.votes(rows)) == [
        (prefs.DONE_WEIGHT, prefs.DONE_WEIGHT), (prefs.ACT_SENT, prefs.ACT_SENT), (1.0, 1.0)]
    # A push cleared within the hour earns its kind nothing.
    pushed = NOW - 3600
    quick = [signal(30 + n, pushed + 60 + n, 1.0, what="done", weight=prefs.DONE_WEIGHT, pushed=pushed)
             for n in range(3)]
    assert learn(quick).loudness("interest") == 0


def test_a_reset_of_one_kind_leaves_another_kinds_cleared_done_cleared():
    run = [signal(1, NOW - 60, 1.0, what="done", weight=prefs.DONE_WEIGHT, kind="date"),
           signal(2, NOW - 57, 1.0, what="done", weight=prefs.DONE_WEIGHT, kind="promise")]
    assert learn(run).votes == 0
    # Forgetting the date card's Done doesn't turn the promise card's into a vote.
    assert prefs.learn(run, NOW, resets=[("kind", "date", NOW - 1)]).votes == 0


def test_a_kind_whose_pushes_cancel_out_is_neither_louder_nor_quieter():
    at = NOW - DAY
    acted = signal(1, at, 1.0, what="act", weight=prefs.ACT_OPENED, kind="date", pushed=at - 60)
    left = [ignored(2 + n, at - prefs.IGNORED_S, kind="date") for n in range(2)]
    learned = learn([acted] + left)
    assert learned.loudness("date") == 0 and "date" not in learned.pushes
    assert not [entry for entry in learned.preferences() if entry["scope"] in (prefs.LOUD, prefs.QUIET)]


def ignored(card, pushed, **kw):
    return signal(card, pushed + prefs.IGNORED_S, 0.0, what="ignored", weight=prefs.IGNORED_WEIGHT, pushed=pushed,
                  **kw)


def test_a_push_left_alone_is_a_small_no_until_something_says_otherwise():
    pushed = NOW - 3 * DAY
    assert [(vote.useful, vote.weight) for vote in prefs.votes([ignored(1, pushed)])] == [
        (0.0, prefs.IGNORED_WEIGHT)]
    # A thumb, Do it or a lone Done later replaces it.
    for later in (signal(1, NOW, 1.0), signal(1, NOW, 1.0, what="act", weight=prefs.ACT_OPENED),
                  signal(1, NOW, 1.0, what="done", weight=prefs.DONE_WEIGHT)):
        assert [vote.useful > 0 for vote in prefs.votes([ignored(1, pushed), later])] == [True]
    # Cleared with the rest of the screen, it stays one.
    run = [signal(1, NOW, 1.0, what="done", weight=prefs.DONE_WEIGHT),
           signal(2, NOW + 2, 1.0, what="done", weight=prefs.DONE_WEIGHT)]
    assert [(vote.useful, vote.weight) for vote in prefs.votes([ignored(1, pushed)] + run)] == [
        (0.0, prefs.IGNORED_WEIGHT)]


def test_pushes_left_alone_make_their_kind_quieter_until_it_stops_pushing():
    pushed = NOW - 5 * DAY
    rows = [ignored(n, pushed + n * 3600, kind="date") for n in range(8)]
    learned = learn(rows)
    assert learned.loudness("date") == -prefs.QUICK_MAX and learned.pushes == {"date": 8}
    assert learned.loudness("interest") == 0
    # The false alarms' cost takes a routine pick from a push to the screen; a thumbs up on one isn't one.
    attrs = prefs.attributes("date", "source:calendar", "days")
    score = prefs.score(learned, attrs)
    assert prefs.level(prefs.score(prefs.EMPTY, attrs), "days") == "push"
    assert prefs.level(score, "days", loud=learned.loudness("date")) == "screen"
    assert learn(rows + [signal(0, NOW, 1.0, kind="date")]).pushes == {"date": 7}
    # A kind's acted-on and ignored pushes add up: listed as quieter with the ignored ones behind it.
    acted = [signal(100 + n, NOW - 3600 + 60, 1.0, what="act", weight=prefs.ACT_OPENED, kind="date",
                    pushed=NOW - 3600) for n in range(2)]
    mixed = learn(rows + acted)
    assert mixed.loudness("date") == pytest.approx(
        sum(-prefs.IGNORED_STEP * 0.5 ** ((NOW - row["at"]) / prefs.LONG_S) for row in rows)
        + 2 * prefs.QUICK_STEP * 0.5 ** ((NOW - (NOW - 3600 + 60)) / prefs.LONG_S))
    quiet = next(entry for entry in mixed.preferences() if entry["value"] == "date" and entry["scope"] in
                 (prefs.LOUD, prefs.QUIET))
    assert quiet == {"scope": prefs.QUIET, "value": "date", "effect": round(mixed.loudness("date"), 2), "pushes": 8}
    # A reset of the kind's loudness forgets the ignored pushes too; the small noes stay as votes.
    reset = prefs.learn(rows, NOW, [(prefs.LOUD, "date", NOW)])
    assert reset.loudness("date") == 0 and reset.votes == len(rows)


def evening_habit(kind="followup", start=1):
    """A user who acts on a kind's evening pushes within the hour and leaves
    its morning ones: five of each over the last ten days. Pushes at 08:00
    are the morning's, at 19:00 the evening's (``part_at``)."""
    rows = []
    for n in range(5):
        morning, evening = NOW - (10 - n) * DAY + 8 * 3600, NOW - (10 - n) * DAY + 19 * 3600
        rows.append(signal(start + 2 * n, morning + prefs.IGNORED_S, what="ignored", weight=prefs.IGNORED_WEIGHT,
                           kind=kind, pushed=morning))
        rows.append(signal(start + 2 * n + 1, evening + 600, 1.0, what="act", weight=prefs.ACT_OPENED, kind=kind,
                           pushed=evening))
    return rows


def part_at(at):
    hour = (at % DAY) / 3600
    return "morning" if 7 <= hour < 12 else "midday" if 12 <= hour < 17 else "evening" if 17 <= hour < 22 else "night"


def test_a_part_of_the_day_the_user_leaves_a_kinds_pushes_in_is_quiet_for_it():
    """Stage 7 of Eric's proactive-agents picks (2026-12-05): habits only
    time pushes. The morning goes quiet for follow-ups when the user leaves
    them there and acts on them in the evening; other kinds are untouched."""
    found = prefs.habits(evening_habit(), part_at, NOW)
    assert found == {"followup": {"morning": (0, 5), "evening": (5, 5)}}
    assert prefs.quiet_parts(found["followup"]) == {"morning"}
    # Under HABIT_MIN pushes in a part, nothing is learned about it.
    few = prefs.habits(evening_habit()[:6], part_at, NOW)["followup"]
    assert few == {"morning": (0, 3), "evening": (3, 3)} and prefs.quiet_parts(few) == set()
    # Left everywhere, there's no better time to wait for: nothing is quiet (loudness says so instead).
    assert prefs.quiet_parts({"morning": (0, 6), "evening": (1, 6)}) == set()


def test_pushes_acted_on_at_night_never_make_the_day_quiet():
    """The night holds pushes anyway (DeepSeek on notifier #1330): with
    the user acting only there, nothing in the day may go quiet, or every
    push of the kind would wait for the brief."""
    rows = []
    for n in range(5):
        morning, night = NOW - (10 - n) * DAY + 8 * 3600, NOW - (10 - n) * DAY + 23 * 3600
        rows.append(signal(2 * n + 1, morning + prefs.IGNORED_S, what="ignored", weight=prefs.IGNORED_WEIGHT,
                           kind="followup", pushed=morning))
        rows.append(signal(2 * n + 2, night + 600, 1.0, what="act", weight=prefs.ACT_OPENED, kind="followup",
                           pushed=night))
    found = prefs.habits(rows, part_at, NOW)
    assert found == {"followup": {"morning": (0, 5)}} and prefs.quiet_parts(found["followup"]) == set()
    # With the night turned off its hours push like the rest of the day, so
    # acting there is acting (notifier issue 1332); the night itself is never quiet.
    found = prefs.habits(rows, part_at, NOW, with_night=True)
    assert found == {"followup": {"morning": (0, 5), "night": (5, 5)}}
    assert prefs.quiet_parts(found["followup"]) == {"morning"}


def test_habits_count_a_quick_thumb_up_not_a_clearing_done_and_forget_on_reset():
    pushed = NOW - DAY + 19 * 3600
    rows = [signal(1, pushed + 300, 1.0, kind="followup", pushed=pushed),  # thumbs up: acted
            signal(2, pushed + 300, 0.0, kind="followup", pushed=pushed),  # thumbs down: neither
            signal(3, pushed + 600, 1.0, what="done", weight=prefs.DONE_WEIGHT, kind="followup", pushed=pushed),
            signal(4, pushed + 605, 1.0, what="done", weight=prefs.DONE_WEIGHT, kind="followup", pushed=pushed),
            signal(5, pushed + 2 * 3600, 1.0, what="act", weight=prefs.ACT_OPENED, kind="followup", pushed=pushed)]
    # 3 and 4 were clearing the screen, 5 came after QUICK_S without being left: only 1 counts.
    assert prefs.habits(rows, part_at, NOW) == {"followup": {"evening": (1, 1)}}
    old = NOW - prefs.HABIT_S - DAY
    assert prefs.habits([signal(9, old + 60, 1.0, kind="followup", pushed=old)], part_at, NOW) == {}
    reset = [(prefs.HABIT, "followup", NOW - 1)]
    assert prefs.habits(evening_habit(), part_at, NOW, reset) == {}
    assert prefs.habits(evening_habit(kind="deadline"), part_at, NOW, reset)["deadline"]["morning"] == (0, 5)
    assert prefs.habits(evening_habit(), part_at, NOW, [(prefs.EVERYTHING, "", NOW - 1)]) == {}
    # A habit reset forgets no votes, and a vote reset forgets no habit.
    assert prefs.forget(evening_habit(), reset) == evening_habit()
