"""
tests/test_index_choice.py - A dictated NDVI or NDWI is confirmed before a job starts

The check itself (index_choice.py) and the agent around it, with a scripted
model and in-memory stubs. Imports without FastAPI.
"""

import pytest

from eo_brain.agent.index_choice import index_unclear, names_another_place, same_place
from eo_brain.agent.llm import UserMessage
from eo_brain.agent.providers.scripted import relay_tool_results
from evals.stubs import StubGeocoder
from tests.test_agent_brain import FIXED_NOW, GAZETTEER, REGION, Harness, call, place_harness, text

CLARIFY_NDVI = {"kind": "index", "heard": "ndvi", "options": ["ndvi", "ndwi"]}


@pytest.mark.parametrize("message,location,algorithm,unclear", [
    ("NDVI su Pisa", "Pisa", "ndvi", True),
    ("ndwi a Pisa", "Pisa", "ndwi", True),
    ("Show me the NDVI of Pisa", "Pisa", "ndvi", True),
    ("ndv Pisa", "Pisa", "ndvi", True),
    ("NDW Pisa", "Pisa", "ndwi", True),
    ("NDVUI su Pisa", "Pisa", "ndvi", True),
    ("NDVWI su Pisa", "Pisa", "ndwi", True),
    ("Ndiw su Pisa", "Pisa", "ndwi", True),
    ("NDVI e NDVWI su Pisa", "Pisa", "ndvi", True),
    ("NDVVE su Pisa", "Pisa", "ndvi", True),
    ("enne di vu vu i su Pisa", "Pisa", "ndvi", True),
    ("Analisi a Ndola", "Ndola", "ndvi", False),
    ("NDVI a Ndola", "Ndola", "ndvi", True),
    ("vegetazione a Enna", "Enna", "ndvi", False),
    ("NDWI su Pisa", "Pisa", "ndvi", True),
    ("vegetazione su Pisa", "Pisa", "ndvi", False),
    ("acqua a Pisa", "Pisa", "ndwi", False),
    ("yes", "Pisa", "ndvi", False),
    ("NDVI e NDWI su Pisa", "Pisa", "ndvi", False),
    ("NDVI, la vegetazione di Pisa", "Pisa", "ndvi", False),
    ("NDVI del verde di Pisa", "Pisa", "ndvi", False),
    ("NDVI vegetation of Pisa", "Pisa", "ndvi", False),
    ("Greenness, NDVI, of Pisa", "Pisa", "ndvi", False),
    ("NDWI dell'acqua a Pisa", "Pisa", "ndwi", False),
    ("NDWI delle ACQUE di Pisa", "Pisa", "ndwi", False),
    ("NDWI risorse idriche a Pisa", "Pisa", "ndwi", False),
    ("NDWI water in Pisa", "Pisa", "ndwi", False),
    ("NDVI dell'acqua a Pisa", "Pisa", "ndvi", True),
    ("NDVI dell'acqua a Pisa", "Pisa", "ndwi", False),
    ("NDVI acqua e vegetazione a Pisa", "Pisa", "ndvi", True),
    ("NDVI Green Bay", "Green Bay", "ndvi", True),
    ("NDWI Valle dell'Acqua", "Valle dell'Acqua", "ndwi", True),
    ("NDWI acqua in Valle dell'Acqua", "Valle dell'Acqua", "ndwi", False),
    ("MNDWI su Pisa", "Pisa", "ndwi", False),
    ("MNDWI su Pisa", "Pisa", "mndwi", False),
    ("NDVI su Pisa", "Pisa", "flood", False),
    ("NDVI su Pisa", "Pisa", "lisa", False),
])
def test_index_unclear(message, location, algorithm, unclear):
    assert index_unclear(message, location, algorithm) is unclear


@pytest.mark.parametrize("message,location,algorithm,unclear", [
    ("NDWI", "Pisa", "ndwi", False),
    ("acqua", "Pisa", "ndwi", False),
    ("la vegetazione", "Pisa", "ndvi", False),
    ("NDVI, la vegetazione", "Pisa", "ndvi", False),
    ("NDWI", "Pisa", "ndvi", True),
    ("NDVI", "Pisa", "ndvi", True),
    ("NDVI", "Pisa", "ndwi", True),
    ("NDVUI", "Pisa", "ndwi", True),
    ("NDVWI", "Pisa", "ndwi", True),
    ("NDIW", "Pisa", "ndwi", True),
    ("NDVVE", "Pisa", "ndvi", True),
    ("sì", "Pisa", "ndvi", True),
    ("la prima", "Pisa", "ndvi", True),
    ("la seconda", "Pisa", "ndwi", True),
    ("NDVI e NDWI", "Pisa", "ndwi", True),
    ("vegetazione o acqua", "Pisa", "ndvi", True),
    ("NDWI, vegetazione", "Pisa", "ndwi", True),
    ("acqua", "Valle dell'Acqua", "ndwi", False),
    ("Valle dell'Acqua", "Valle dell'Acqua", "ndwi", True),
    ("yes", "Pisa", "flood", False),
])
def test_index_unclear_in_the_answer(message, location, algorithm, unclear):
    assert index_unclear(message, location, algorithm, answering=True) is unclear


def launch(location="Pisa", algorithm="ndvi", **period):
    return call("launch_analysis", location=location, algorithm=algorithm, **period)


def say(h, message, *steps, session="s1", input_mode="voice"):
    h.add(*steps)
    return h.agent.run(message, session, input_mode=input_mode)


def pending(h, session="s1"):
    return h.sessions.get_or_create(session).get_context("pending_index")


def ask(h, **period):
    return say(h, "NDVI su Pisa", launch(**period), relay_tool_results)


def test_a_dictated_acronym_asks_and_creates_nothing():
    h = Harness()
    res = ask(h)
    [inv] = res.tool_calls
    assert res.job_id is None and h.repo.all() == [] and h.geocoder.queries == []
    assert inv.result["needs_user"] is True and "'NDVI' was heard" in inv.result["error"]
    assert inv.result["options"] == [{"algorithm": "ndvi", "measures": "vegetation"},
                                     {"algorithm": "ndwi", "measures": "water"}]
    assert "vegetation or water" in inv.result["action_required"]
    assert res.clarify == CLARIFY_NDVI == res.to_api_dict()["clarify"]
    assert pending(h) == {"location": "Pisa", "place": None, "algorithm": "ndvi",
                          "request": "NDVI su Pisa", "days_back": 30, "start_date": None, "end_date": None}


def test_typed_text_is_never_asked():
    h = Harness()
    res = say(h, "NDVI su Pisa", launch(), relay_tool_results, input_mode="text")
    assert res.job_id is not None and res.clarify is None and pending(h) is None


@pytest.mark.parametrize("message,algorithm", [("acqua a Pisa", "ndwi"), ("vegetazione a Pisa", "ndvi")])
def test_a_meaning_word_launches_at_once(message, algorithm):
    h = Harness()
    res = say(h, message, launch(algorithm=algorithm), relay_tool_results)
    assert res.job_id is not None and res.clarify is None


@pytest.mark.parametrize("message,algorithm", [("MNDWI su Pisa", "mndwi"), ("flood Pisa", "flood"),
                                               ("lisa Pisa", "lisa")])
def test_other_analyses_are_never_asked(message, algorithm):
    h = Harness()
    assert say(h, message, launch(algorithm=algorithm), relay_tool_results).job_id is not None


def test_the_answer_launches_the_remembered_period_with_the_chosen_index():
    h = Harness()
    ask(h, start_date="2025-08-01", end_date="2025-09-30")
    res = say(h, "l'acqua", launch(algorithm="ndwi"), relay_tool_results)
    note = h.provider.calls[-2].messages[0].text
    assert note.startswith("[Context from the app, not written by the user")
    assert "for 'Pisa' (2025-08-01 to 2025-09-30)" in note
    assert "start_date 2025-08-01 and end_date 2025-09-30" in note and note.endswith("User message: l'acqua")
    [job] = h.repo.all()
    assert res.job_id == str(job.id) and job.algorithm == "ndwi" and res.clarify is None
    assert (str(job.start_date.date()), str(job.end_date.date())) == ("2025-08-01", "2025-09-30")
    assert job.params["geocoded_name"] == "Pisa, Toscana, Italia"


def test_a_bare_ndwi_answer_is_accepted():
    h = Harness()
    ask(h, days_back=90)
    res = say(h, "NDWI", launch(algorithm="ndwi"), relay_tool_results)
    [job] = h.repo.all()
    assert res.job_id == str(job.id) and job.algorithm == "ndwi"
    assert (job.end_date - job.start_date).days == 90 and job.end_date == FIXED_NOW


@pytest.mark.parametrize("heard", ["NDVI", "NDVUI", "NDVWI", "NDIW", "NDVVE", "sì", "la prima"])
def test_another_acronym_in_the_answer_is_asked_again_for_the_same_request(heard):
    h = Harness()
    ask(h, start_date="2025-08-01", end_date="2025-09-30")
    first = pending(h)
    for _ in range(2):  # no limit on repeats
        res = say(h, heard, launch(), relay_tool_results)
        [inv] = res.tool_calls
        assert res.job_id is None and h.repo.all() == [] and res.clarify == CLARIFY_NDVI
        assert "does not say clearly" in inv.result["error"]
        assert '"vegetazione" or "acqua"' in inv.result["action_required"]
        assert pending(h) == first and first["request"] == "NDVI su Pisa"
        note = h.provider.calls[-2].messages[0].text
        assert "The user's request was: 'NDVI su Pisa'; reply in the language of that request" in note
    res = say(h, "acqua", launch(algorithm="ndwi"), relay_tool_results)
    [job] = h.repo.all()
    assert res.job_id == str(job.id) and job.algorithm == "ndwi"
    assert job.params["geocoded_name"] == "Pisa, Toscana, Italia"
    assert (str(job.start_date.date()), str(job.end_date.date())) == ("2025-08-01", "2025-09-30")


def test_a_rerun_answered_with_an_acronym_keeps_its_bbox():
    h = place_harness()
    say(h, "vegetazione vallata del Casentino", launch(location="vallata del Casentino"), relay_tool_results)
    queries = list(h.geocoder.queries)
    say(h, "ora NDWI", call("rerun_with_different_algorithm", algorithm="ndwi"), relay_tool_results)
    again = say(h, "NDVI", call("rerun_with_different_algorithm", algorithm="ndvi"), relay_tool_results)
    assert again.job_id is None and pending(h)["place"].name == REGION
    say(h, "acqua", call("rerun_with_different_algorithm", algorithm="ndwi"), relay_tool_results)
    first, second = h.repo.all()
    assert second.algorithm == "ndwi" and second.bbox == first.bbox and h.geocoder.queries == queries


def test_a_typed_answer_is_never_asked():
    h = Harness()
    ask(h)
    res = say(h, "NDVI", launch(), relay_tool_results, input_mode="text")
    assert res.job_id is not None and res.clarify is None


def test_a_different_place_in_the_next_turn_is_asked_again():
    h = Harness()
    ask(h)
    res = say(h, "NDVI su Firenze", launch(location="Firenze"), relay_tool_results)
    assert res.job_id is None and res.clarify == CLARIFY_NDVI and pending(h)["location"] == "Firenze"


def test_the_question_expires_after_one_turn():
    h = Harness()
    ask(h)
    say(h, "grazie", text("Prego."))
    assert pending(h) is None
    res = ask(h)
    assert res.job_id is None and res.clarify == CLARIFY_NDVI
    assert h.provider.calls[-2].messages == [UserMessage(text="NDVI su Pisa")]


def test_a_second_launch_in_the_refused_turn_is_blocked():
    h = Harness()
    res = say(h, "NDVI su Pisa", launch(), launch(algorithm="vegetation"), text("..."))
    assert h.repo.all() == [] and res.tool_calls[1].result["blocked"] is True


def test_rerun_on_the_session_area_keeps_the_exact_bbox_through_the_question():
    h = place_harness()
    say(h, "vegetazione vallata del Casentino", launch(location="vallata del Casentino"), relay_tool_results)
    queries = list(h.geocoder.queries)
    asked = say(h, "ora NDWI", call("rerun_with_different_algorithm", algorithm="ndwi"), relay_tool_results)
    assert asked.job_id is None and asked.clarify["heard"] == "ndwi"
    assert pending(h)["location"] == REGION and pending(h)["place"].name == REGION
    res = say(h, "l'acqua", call("rerun_with_different_algorithm", algorithm="water"), relay_tool_results)
    first, second = h.repo.all()
    assert res.job_id == str(second.id) and second.algorithm == "ndwi"
    assert second.bbox == first.bbox and second.params["geocoded_name"] == REGION
    assert h.geocoder.queries == queries


def test_a_rerun_answer_is_about_the_asked_place_not_the_last_analysis():
    h = Harness()
    say(h, "vegetazione a Firenze", launch(location="Firenze"), relay_tool_results)
    ask(h, days_back=7)
    say(h, "acqua", call("rerun_with_different_algorithm", algorithm="ndwi"), relay_tool_results)
    second = h.repo.all()[-1]
    assert second.params["geocoded_name"] == "Pisa, Toscana, Italia" and second.algorithm == "ndwi"
    assert (second.end_date - second.start_date).days == 7


def test_an_index_question_followed_by_a_place_question():
    h = place_harness()
    say(h, "NDVI Casentino", launch(location="Casentino", days_back=60), relay_tool_results)
    assert h.geocoder.queries == []
    asked = say(h, "vegetazione", launch(location="Casentino", days_back=60), relay_tool_results)
    assert asked.job_id is None and asked.clarify is None and asked.tool_calls[0].result["candidates"]
    res = say(h, "NDVI, quello di Arezzo", launch(location=REGION), relay_tool_results)
    [job] = h.repo.all()
    assert res.job_id == str(job.id) and res.clarify is None and job.params["geocoded_name"] == REGION
    assert (job.end_date - job.start_date).days == 60


def test_a_place_answer_that_changes_the_index_is_asked():
    h = place_harness()
    say(h, "vegetazione Casentino", launch(location="Casentino"), relay_tool_results)
    res = say(h, "NDWI, quello di Arezzo", launch(location=REGION, algorithm="ndwi"), relay_tool_results)
    assert res.job_id is None and res.clarify["heard"] == "ndwi" and pending(h)["place"].name == REGION


def test_call_tool_is_never_gated():
    h = Harness()
    out = h.agent.call_tool("launch_analysis", {"location": "Pisa", "algorithm": "ndvi"}, session_id="s1")
    assert out.created_jobs and pending(h) is None


@pytest.mark.parametrize("reply,spoken", [
    ("Avviata l'analisi su Pisa.", "Avviata l'analisi su Pisa."),
    ("", "Period analysed: 2025-09-01 to 2025-09-15."),
])
def test_the_added_period_sentence_is_shown_but_not_spoken(reply, spoken):
    h = Harness([launch(start_date="2025-09-01", end_date="2025-09-15"), text(reply)])
    res = h.agent.run("vegetazione a Pisa", "s1", response_mode="voice", input_mode="voice")
    assert res.text.endswith("Period analysed: 2025-09-01 to 2025-09-15.")
    assert res.spoken_text == spoken


# -- The answer turn with a location the model rewrote or derived --

TOWNS = [{"name": f"{n}, Toscana, Italia", "aliases": [n], "bbox": box} for n, box in
         (("Lucca", [10.45, 43.80, 10.55, 43.88]), ("Livorno", [10.29, 43.50, 10.37, 43.58]))]


def towns_harness():
    h = Harness()
    h.geocoder = h.agent.geocode = StubGeocoder(GAZETTEER + TOWNS)
    return h


@pytest.mark.parametrize("message,location,asked,another", [
    ("sì", "Pisa, Italia", "Pisa", False),
    ("la vegetazione della città vicina", "Livorno", "Pisa", False),
    ("no, NDVI su Lucca", "Lucca", "Pisa", True),
    ("Marina di Pisa", "Marina di Pisa", "Pisa", True),
    ("Pisa", "Pisa", "Pisa", False),
    ("sì, quella di prima", "provincia di Pisa", "Pisa", False),
    ("la provincia di Pisa", "provincia di Pisa", "Pisa", True),
])
def test_names_another_place(message, location, asked, another):
    assert names_another_place(message, location, asked) is another


def test_same_place():
    assert same_place("Pisa", "Pisa, Italia") and same_place("PISA, Italia", "pisa")
    assert not same_place("Livorno", "Pisa") and not same_place("Pisa, Italia", "Lucca, Italia")


@pytest.mark.parametrize("location", ["Pisa, Italia", "Livorno"])
def test_yes_with_a_location_the_user_did_not_name_is_asked_again(location):
    h = towns_harness()
    ask(h, days_back=90)
    first = pending(h)
    res = say(h, "sì", launch(location=location), relay_tool_results)
    assert res.job_id is None and h.repo.all() == [] and h.geocoder.queries == []
    assert res.clarify == CLARIFY_NDVI and "does not say clearly" in res.tool_calls[0].result["error"]
    assert pending(h) == first  # the place, period and request first asked about


def test_a_rewritten_location_keeps_the_stored_place_and_period():
    h = place_harness()
    say(h, "vegetazione vallata del Casentino", launch(location="vallata del Casentino"), relay_tool_results)
    say(h, "ora NDWI", call("rerun_with_different_algorithm", algorithm="ndwi"), relay_tool_results)
    queries = list(h.geocoder.queries)
    say(h, "acqua", launch(location=f"{REGION}, Europe", algorithm="ndwi"), relay_tool_results)
    first, second = h.repo.all()
    assert second.bbox == first.bbox and second.params["geocoded_name"] == REGION
    assert h.geocoder.queries == queries


def test_acqua_with_a_rewritten_location_runs_on_the_asked_period():
    h = towns_harness()
    ask(h, days_back=90)
    res = say(h, "acqua", launch(location="Pisa, Italia", algorithm="ndwi"), relay_tool_results)
    [job] = h.repo.all()
    assert res.job_id == str(job.id) and job.algorithm == "ndwi"
    assert job.params["geocoded_name"] == "Pisa, Toscana, Italia"
    assert (job.end_date - job.start_date).days == 90


def test_a_derived_location_is_geocoded_as_given():
    h = towns_harness()
    ask(h, days_back=90)
    res = say(h, "la vegetazione della città vicina", launch(location="Livorno"), relay_tool_results)
    [job] = h.repo.all()
    assert res.job_id == str(job.id) and h.geocoder.queries == ["Livorno"]
    assert job.params["geocoded_name"] == "Livorno, Toscana, Italia"
    assert (job.end_date - job.start_date).days == 30


def test_another_named_place_is_a_new_request():
    h = towns_harness()
    ask(h, days_back=90)
    res = say(h, "no, NDVI su Lucca", launch(location="Lucca"), relay_tool_results)
    assert res.job_id is None and res.clarify == CLARIFY_NDVI
    assert "which may not be what was said" in res.tool_calls[0].result["error"]
    assert (pending(h)["location"], pending(h)["request"]) == ("Lucca", "no, NDVI su Lucca")
    res = say(h, "la vegetazione di Lucca", launch(location="Lucca"), relay_tool_results)
    [job] = h.repo.all()
    assert res.job_id == str(job.id) and job.params["geocoded_name"] == "Lucca, Toscana, Italia"


def test_an_unknown_input_mode_is_an_error():
    with pytest.raises(ValueError, match="input_mode"):
        Harness().agent.run("ciao", "s1", input_mode="sing")
