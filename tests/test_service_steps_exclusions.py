"""Coverage for the SVC-340 steps + exclusions columns.

Both are nullable JSONB lists, shown only on the service detail page. The
invariants: the detail route returns them in order when set and present-and-null
when unset (the frontend hides the section on null), and the list route leaves
them out so the home-page payload stays lean.

The seed text lives in ``app.seed_data.service_details``; the seed scripts apply
it after creating services, and the workbook must still name every seeded service.
"""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.config import Settings
from app.models.category import Category
from app.models.service import Service
from app.schemas.service import ServiceDetailResponse, ServiceStep
from app.seed_data import service_details
from app.seed_data.service_details import (
    COMMON_FAQS,
    SERVICE_DETAILS,
    apply_service_details,
    service_details_params,
    svc_340_details_params,
)
from scripts.seed_pricing_from_xlsx import DEFAULT_XLSX, _slug, parse_workbook

AC = ("ac", "Split AC foam-jet service")
COCKROACH = ("pest-control", "Cockroach control")
WASHING_MACHINE = ("appliances", "Washing machine repair")
PAINTING = ("painting", "Full room painting")


async def _make_service(db_session, **overrides):
    suffix = uuid4().hex[:6]
    cat = Category(name=f"Cat {suffix}", slug=f"cat-{suffix}", is_active=True, sort_order=1)
    db_session.add(cat)
    await db_session.flush()
    service = Service(
        category_id=cat.id,
        name=f"Svc {suffix}",
        base_price=100.0,
        duration_minutes=60,
        is_active=True,
        **overrides,
    )
    db_session.add(service)
    await db_session.flush()
    return service


@pytest.mark.asyncio
async def test_get_service_detail_returns_steps_and_exclusions_in_order(client, db_session):
    steps = ["Arrives with tools", "Inspects the area", "Does the work", "Cleans up"]
    exclusions = ["Does not include spare parts", "Does not include civil work"]
    service = await _make_service(db_session, steps=steps, exclusions=exclusions)

    response = await client.get(f"/api/v1/services/{service.id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["steps"] == steps
    assert body["exclusions"] == exclusions


@pytest.mark.asyncio
async def test_get_service_detail_returns_null_when_unset(client, db_session):
    """Present-and-null, not missing: null is how the frontend knows to hide
    the section."""
    service = await _make_service(db_session)

    response = await client.get(f"/api/v1/services/{service.id}")

    assert response.status_code == 200, response.text
    body = response.json()
    assert "steps" in body and body["steps"] is None
    assert "exclusions" in body and body["exclusions"] is None


@pytest.mark.asyncio
async def test_list_services_leaves_out_steps_and_exclusions(client, db_session):
    service = await _make_service(
        db_session, steps=["Arrives with tools"], exclusions=["Does not include parts"]
    )

    response = await client.get(f"/api/v1/services?category_id={service.category_id}")

    assert response.status_code == 200, response.text
    matched = [s for s in response.json() if s["id"] == str(service.id)]
    assert matched, "seeded service missing from list response"
    assert "steps" not in matched[0]
    assert "exclusions" not in matched[0]


# ---------------------------------------------------------------------------
# Seed data (app/seed_data/service_details.py)
# ---------------------------------------------------------------------------


def test_seed_data_is_ten_services_in_ticket_shape():
    assert len(SERVICE_DETAILS) == 10
    assert len({slug for slug, _ in SERVICE_DETAILS}) == 10, "one service per sub-category"
    for key, details in SERVICE_DETAILS.items():
        assert set(details) - {"duration_minutes"} == {
            "steps",
            "exclusions",
            "included_items",
            "faqs",
        }, key
        assert 4 <= len(details["steps"]) <= 6, key
        assert 2 <= len(details["exclusions"]) <= 4, key
        titles = [step["title"] for step in details["steps"]]
        texts = titles + details["exclusions"] + details["included_items"]
        assert all(isinstance(s, str) and s.strip() for s in texts), key


def test_every_seeded_service_validates_as_a_detail_response():
    """What the UPDATE writes must parse as ServiceDetailResponse, or GET
    /services/{id} 500s for that service — e.g. a mixed string/object steps
    list, a step without a title, or a FAQ missing its answer."""
    base = {
        "id": uuid4(),
        "category_id": uuid4(),
        "name": "x",
        "description": None,
        "base_price": 1.0,
        "duration_minutes": 60,
        "is_active": True,
        "created_at": datetime.now(UTC),
        "icon_key": None,
    }
    for params in service_details_params():
        content = {
            col: json.loads(params[col])
            for col in ("steps", "exclusions", "included_items", "faqs")
        }
        parsed = ServiceDetailResponse.model_validate({**base, **content})
        key = (params["category_slug"], params["name"])
        assert all(isinstance(step, ServiceStep) for step in parsed.steps), key
        assert parsed.included_items and parsed.faqs, key
        assert parsed.hero_image_url is None and parsed.before_after_photos is None, key


def test_steps_have_one_shape_per_service_and_known_icons():
    """Durations are all-or-nothing per service (painting carries none), and
    icons stay within the keywords the frontend maps."""
    known_icons = {
        "search", "inspect", "wind", "dust", "bath", "bathroom", "kitchen",
        "degrease", "sparkles", "mop", "finish", "review",
    }  # fmt: skip
    untimed = {"painting"}
    for (slug, name), details in SERVICE_DETAILS.items():
        steps = details["steps"]
        assert all(set(step) <= {"title", "duration_minutes", "icon"} for step in steps), name
        assert all(step["icon"] in known_icons for step in steps), name
        timed = ["duration_minutes" in step for step in steps]
        assert all(timed) or not any(timed), name
        assert any(timed) == (slug not in untimed), name


def test_timed_steps_add_up_to_the_hour_the_service_shows():
    """Every timed service shows the pricing seed's 60, so its steps must add
    up to it — including the three timed in the SVC-400 follow-up."""
    for (slug, name), details in SERVICE_DETAILS.items():
        if slug == "painting":
            continue
        assert "duration_minutes" not in details, name
        assert sum(step["duration_minutes"] for step in details["steps"]) == 60, name
    assert [s["duration_minutes"] for s in SERVICE_DETAILS[AC]["steps"]] == [5, 10, 30, 10, 5]
    assert [s["duration_minutes"] for s in SERVICE_DETAILS[COCKROACH]["steps"]] == [
        5,
        10,
        25,
        15,
        5,
    ]
    assert [s["duration_minutes"] for s in SERVICE_DETAILS[WASHING_MACHINE]["steps"]] == [
        5,
        15,
        5,
        25,
        10,
    ]


def test_painting_is_untimed_with_a_one_day_total():
    painting = SERVICE_DETAILS[PAINTING]
    assert painting["duration_minutes"] == 480
    assert all("duration_minutes" not in step for step in painting["steps"])
    params = {(p["category_slug"], p["name"]): p for p in service_details_params()}
    assert params[PAINTING]["duration_minutes"] == 480
    assert all(p["duration_minutes"] is None for k, p in params.items() if k != PAINTING)


def test_common_faqs_are_appended_once_after_each_services_own():
    for params in service_details_params():
        faqs = json.loads(params["faqs"])
        own = SERVICE_DETAILS[(params["category_slug"], params["name"])]["faqs"]
        assert faqs == own + COMMON_FAQS, params["name"]
        for common in COMMON_FAQS:
            assert faqs.count(common) == 1, (params["name"], common["question"])
    # Written once: no service lists a shared question among its own.
    common_questions = {faq["question"] for faq in COMMON_FAQS}
    for details in SERVICE_DETAILS.values():
        assert not common_questions & {faq["question"] for faq in details["faqs"]}


def test_the_shared_cancel_faq_states_the_real_fee():
    """FAILURE CAUGHT: the cancel answer drifting from what is charged
    (SVC-178): an amount other than CANCELLATION_FEE_PAISE, the old "free up
    to 2 hours before" rule, or a fee promised to cash customers (SVC-554)."""
    answer = COMMON_FAQS[0]["answer"]
    cancelling, rescheduling = answer.split("You can reschedule")
    fee = Settings.model_fields["CANCELLATION_FEE_PAISE"].default // 100
    assert f"\u20b9{fee} fee applies if you paid online" in cancelling
    assert "until a professional accepts" in cancelling
    assert "Cash bookings have no cancellation fee" in cancelling
    assert "2 hours" not in cancelling
    assert "2 hours" in rescheduling


def test_svc_340_params_keep_the_step_titles_as_strings():
    """The frozen SVC-340 statement (and the SVC-400 content downgrade) writes
    the titles as plain strings, the shape SVC-340 shipped."""
    for params in svc_340_details_params():
        details = SERVICE_DETAILS[(params["category_slug"], params["name"])]
        assert json.loads(params["steps"]) == [step["title"] for step in details["steps"]]
        assert set(params) == {"category_slug", "name", "steps", "exclusions"}


@pytest.mark.skipif(not DEFAULT_XLSX.exists(), reason="pricing workbook not checked out")
def test_every_seeded_service_is_in_the_pricing_workbook():
    """The pricing re-seed recreates services from the workbook. A key it no
    longer names would lose its text silently, so a rename must fail here."""
    workbook = {(_slug(r.category_name), r.service_name) for r in parse_workbook(DEFAULT_XLSX)}
    assert set(SERVICE_DETAILS) <= workbook, sorted(set(SERVICE_DETAILS) - workbook)


async def _get_or_make_category(db_session, slug: str) -> Category:
    cat = (
        await db_session.execute(select(Category).where(Category.slug == slug))
    ).scalar_one_or_none()
    if cat is None:
        cat = Category(name=f"SVC-340 {slug}", slug=slug, is_active=True, sort_order=1)
        db_session.add(cat)
        await db_session.flush()
    return cat


@pytest.mark.asyncio
async def test_apply_service_details_fills_new_services_and_reports_unmatched_keys(
    db_session, monkeypatch
):
    """What the seed scripts do: create services, then apply. The services are
    left pending (not flushed), as the scripts leave them. A key with no service
    is reported, not skipped silently."""
    missing_key = ("svc-340-nowhere", "No such service")
    monkeypatch.setattr(
        service_details,
        "SERVICE_DETAILS",
        {
            **SERVICE_DETAILS,
            missing_key: {
                "steps": [{"title": "Step one"}],
                "exclusions": ["Not this"],
                "included_items": ["This"],
                "faqs": [],
            },
        },
    )
    plumber = await _get_or_make_category(db_session, "plumber")
    salon_men = await _get_or_make_category(db_session, "salon-men")
    drain = Service(
        category_id=plumber.id, name="Drain blockage removal", base_price=99, is_active=True
    )
    haircut = Service(
        category_id=salon_men.id, name="Men's haircut", base_price=259, is_active=True
    )
    other = Service(category_id=salon_men.id, name="Beard styling", base_price=149, is_active=True)
    db_session.add_all([drain, haircut, other])

    unmatched = await apply_service_details(db_session)

    assert missing_key in unmatched
    assert ("plumber", "Drain blockage removal") not in unmatched
    assert ("salon-men", "Men's haircut") not in unmatched
    rows = await db_session.execute(
        text(
            "SELECT id, steps, exclusions, included_items, faqs FROM services "
            "WHERE id IN (:a, :b, :c)"
        ),
        {"a": drain.id, "b": haircut.id, "c": other.id},
    )
    details = {row.id: (row.steps, row.exclusions, row.included_items, row.faqs) for row in rows}

    def expected(key):
        d = SERVICE_DETAILS[key]
        return d["steps"], d["exclusions"], d["included_items"], d["faqs"] + COMMON_FAQS

    assert details[drain.id] == expected(("plumber", "Drain blockage removal"))
    assert details[haircut.id] == expected(("salon-men", "Men's haircut"))
    assert details[other.id] == (None, None, None, None)


@pytest.mark.asyncio
async def test_apply_service_details_sets_paintings_total_and_leaves_the_rest(db_session):
    """The seed path: the pricing re-seed recreates every service at 60, then
    applies. Painting must come out at 480 and the others keep their 60."""
    painting_cat = await _get_or_make_category(db_session, "painting")
    ac_cat = await _get_or_make_category(db_session, "ac")
    painting = Service(
        category_id=painting_cat.id,
        name="Full room painting",
        base_price=999,
        duration_minutes=60,
        is_active=True,
    )
    ac = Service(
        category_id=ac_cat.id,
        name="Split AC foam-jet service",
        base_price=499,
        duration_minutes=60,
        is_active=True,
    )
    db_session.add_all([painting, ac])

    await apply_service_details(db_session)

    rows = await db_session.execute(
        text("SELECT id, duration_minutes, steps FROM services WHERE id IN (:a, :b)"),
        {"a": painting.id, "b": ac.id},
    )
    by_id = {row.id: (row.duration_minutes, row.steps) for row in rows}
    assert by_id[painting.id] == (480, SERVICE_DETAILS[PAINTING]["steps"])
    assert by_id[ac.id] == (60, SERVICE_DETAILS[AC]["steps"])
