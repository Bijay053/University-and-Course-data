"""Tests for generic named delivery/exclusion/study_load assistant actions and study_mode/guards rules."""
from app.services.assistant_named_delivery_actions import parse_named_delivery_plan
from app.services.scraper.extractors.study_mode import classify_study_mode
from app.services.scraper.guards import is_confirmed_host_online_only_page


SAMPLES = [
    {"id": 65311, "name": "Biological Sciences (Biochemistry) BSc (Hons)", "url": "https://www.worcester.ac.uk/courses/biological-biochemistry-bsc-hons"},
    {"id": 65332, "name": "Cricket Coaching and Management Integrated Masters / BSc", "url": "https://www.worcester.ac.uk/courses/cricket-coaching-and-management-integrated-masters"},
    {"id": 65364, "name": "Healthcare Management and Leadership MSc", "url": "https://www.worcester.ac.uk/courses/healthcare-management-and-leadership-msc"},
    {"id": 65401, "name": "Physiotherapy (Pre-registration) MSc", "url": "https://www.worcester.ac.uk/courses/physiotherapy-msc-pre-registration"},
    {"id": 66091, "name": "Applied Sports Performance Analysis MSc", "url": "https://www.worcester.ac.uk/courses/sport-performance-analysis-msc"},
    {"id": 66092, "name": "Nutrition and Lifestyle Medicine PGDip / MSc", "url": "https://www.worcester.ac.uk/courses/nutrition-and-lifestyle-practice-pgdip-msc"},
    {"id": 61394, "name": "Filmmaking BA (Hons)", "url": "https://www.worcester.ac.uk/courses/filmmaking-ba-hons"},
]


def test_parse_compound_exclude_study_mode_and_study_load():
    prompt = (
        'EXCLUDE Nutrition and Lifestyle Medicine PGDip/MSc and Applied Sports Performance Analysis MSc; '
        'set study_mode On Campus on Physiotherapy MSc Pre-registration, Healthcare Management and Leadership MSc, '
        'Cricket Coaching and Management Integrated Masters, Biological Sciences (Biochemistry) BSc. '
        'Also 45 pending rows have study_load null though they are full-time courses - set Full Time from evidence.'
    )
    plan = parse_named_delivery_plan(prompt, SAMPLES)
    assert plan is not None
    assert [r["id"] for r in plan["exclude_rows"]] == [66091, 66092]
    assert len(plan["study_mode_ops"]) == 1
    mode, rows = plan["study_mode_ops"][0]
    assert mode == "On Campus"
    assert [r["id"] for r in rows] == [65311, 65332, 65364, 65401]
    assert plan["fill_study_load_null"] is True


def test_study_mode_online_distance_and_not_blended_for_campus_online_lectures():
    m1, _, _ = classify_study_mode(
        "<main><h1>Nutrition and Lifestyle Medicine</h1>"
        "<p>This is a flexible online programme with one block of mandatory face-to-face attendance.</p></main>"
    )
    assert m1 == "Online"

    m2, _, _ = classify_study_mode(
        "<main><h1>Applied Sports Performance Analysis MSc</h1>"
        "<p>The programme is delivered primarily through distance learning.</p></main>"
    )
    assert m2 == "Online"

    m3, _, _ = classify_study_mode(
        "<main><h1>Biological Sciences (Biochemistry) BSc (Hons)</h1>"
        "<p>You will be taught through a combination of activities including on-campus and online lectures "
        "and seminars, practical laboratory sessions. Some sessions may be delivered as blended learning via Blackboard.</p></main>"
    )
    assert m3 == "On Campus"

    m4, _, _ = classify_study_mode(
        "<main><h1>Cricket Coaching and Management</h1>"
        "<p>The intensive preparation and blended delivery of these semesters provide students with on-campus practical coaching.</p></main>"
    )
    assert m4 == "On Campus"


def test_guards_exclude_flexible_online_and_primarily_distance_learning():
    assert is_confirmed_host_online_only_page(
        "<html><body><main><h1>Nutrition and Lifestyle Medicine</h1>"
        "<p>This flexible online programme requires one block of mandatory face-to-face attendance.</p></main></body></html>",
        "https://www.worcester.ac.uk/courses/nutrition-and-lifestyle-practice-pgdip-msc",
    ) is True
    assert is_confirmed_host_online_only_page(
        "<html><body><main><h1>Applied Sports Performance Analysis MSc</h1>"
        "<p>The programme is delivered primarily through distance learning.</p></main></body></html>",
        "https://www.worcester.ac.uk/courses/sport-performance-analysis-msc",
    ) is True
    assert is_confirmed_host_online_only_page(
        "<html><body><main><h1>Understanding Domestic Abuse and Sexual Violence MA/PGCert/PGDip</h1>"
        "<p>If you are applying as an International Student, then unfortunately you are not eligible to apply "
        "for the blended learning delivery of the MA; the PGCert is delivered entirely online.</p></main></body></html>",
        "https://www.worcester.ac.uk/courses/understanding-domestic-and-sexual-violence-mapg-certpg-dip",
    ) is True


def test_study_mode_on_campus_expectation_and_numbered_assistant_plan():
    m_phd, _, _ = classify_study_mode(
        "<main><h1>Nursing and Midwifery MPhil and PhD</h1>"
        "<p>We expect full time students to be on campus as much as possible and to attend induction, "
        "teaching, events and supervision in person. Blended workshops may be offered for part-time.</p></main>"
    )
    assert m_phd == "On Campus"

    samples4 = [
        {"id": 65389, "name": "Nursing and Midwifery MPhil and PhD", "url": "https://www.worcester.ac.uk/courses/nursing-and-midwifery-mphilphd"},
        {"id": 61429, "name": "Occupational Psychology MSc", "url": "https://www.worcester.ac.uk/courses/occupational-psychology-msc"},
        {"id": 65434, "name": "Sociology MRes", "url": "https://www.worcester.ac.uk/courses/sociology-mres"},
        {"id": 66095, "name": "Understanding Domestic Abuse and Sexual Violence MA/PGCert/PGDip", "url": "https://www.worcester.ac.uk/courses/understanding-domestic-and-sexual-violence-mapg-certpg-dip"},
    ]
    prompt = (
        "(1) Nursing and Midwifery MPhil and PhD #65389 must be On Campus. "
        "(2) Occupational Psychology MSc #61429 and Sociology MRes #65434 return them to pending. "
        "(3) Understanding Domestic Abuse and Sexual Violence MA #66095 must be EXCLUDED."
    )
    plan = parse_named_delivery_plan(prompt, samples4)
    assert plan is not None
    assert [r["id"] for r in plan["exclude_rows"]] == [66095]
    assert [r["id"] for r in plan["return_pending_rows"]] == [61429, 65434]
    assert plan["study_mode_ops"] == [("On Campus", [samples4[0]])]
