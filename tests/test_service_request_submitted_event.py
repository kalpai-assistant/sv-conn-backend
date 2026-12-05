"""SVC-443: ``service_request.submitted``, the server event behind the similarity
hit rate. Written by ``ServiceRequestService.submit`` after the insert, in the
same transaction; never on a refused submit.

Same setup as SVC-438's tests (its helpers are reused): real Postgres with
pg_trgm, each test with its own categories, SPs and services, and the route's
commit swapped for a flush so the rows roll back.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.marketplace_event import MarketplaceEvent
from app.services.service_request_service import MAX_PENDING_REQUESTS, SUBMITTED_EVENT
from tests.test_sp_service_requests import (
    SIMILARITY,
    URL,
    _ban,
    _body,
    _category,
    _pending,
    _service,
    _sp,
    no_commit,  # noqa: F401 (fixture)
)

# The route commits; this makes it a flush so every test's rows roll back.
pytestmark = pytest.mark.usefixtures("no_commit")


async def _events(db, sp) -> list[MarketplaceEvent]:
    return list(
        (
            await db.execute(
                select(MarketplaceEvent).where(
                    MarketplaceEvent.name == SUBMITTED_EVENT, MarketplaceEvent.sp_id == sp.id
                )
            )
        )
        .scalars()
        .all()
    )


async def test_submit_records_what_the_app_showed(client, db_session, auth_headers):
    """FAILURE CAUGHT: no event, or ``shown_hits`` / ``top_score`` that don't
    match the top 3 the SP app gets from POST /catalog/similarity for the same
    text (uncapped, catalog-only, or a different detector call)."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    # Below the 0.8 block, so the submit goes through: two pending hits from
    # other SPs plus two loose catalog hits, five candidates in all.
    for _ in range(2):
        await _pending(db_session, await _sp(db_session), category, "Window cleaning")
    await _service(db_session, category, "Window washing")
    await _service(db_session, category, "Glass cleaning")
    await _service(db_session, category, "Cleaning of windows and glass")
    headers = auth_headers(str(sp.id), "provider")
    shown = await client.post(
        SIMILARITY,
        json={
            "proposed_name": "Window cleaning",
            "proposed_description": _body(category)["proposed_description"],
            "category_id": str(category.id),
        },
        headers=headers,
    )
    assert shown.status_code == 200, shown.text
    top3 = shown.json()[:3]
    assert len(top3) == 3  # the cap is exercised

    r = await client.post(URL, json=_body(category, "Window cleaning"), headers=headers)

    assert r.status_code == 201, r.text
    (event,) = await _events(db_session, sp)
    assert event.user_id == sp.id
    assert event.payload == {
        "service_request_id": r.json()["id"],
        "shown_hits": 3,
        "top_score": pytest.approx(top3[0]["score"]),
        "confirmed_unique": False,
    }


async def test_confirmed_unique_submit_still_records_hits(client, db_session, auth_headers):
    """FAILURE CAUGHT: the detector still skipped when ``confirmed_unique``, so
    every "mine is different" submit records 0 hits and the rate reads low."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    await _service(db_session, category, "Window cleaning")

    r = await client.post(
        URL,
        json=_body(category, "Window cleaning", confirmed_unique=True),
        headers=auth_headers(str(sp.id), "provider"),
    )

    assert r.status_code == 201, r.text
    (event,) = await _events(db_session, sp)
    assert event.payload["confirmed_unique"] is True
    assert event.payload["shown_hits"] == 1
    assert event.payload["top_score"] >= 0.8


async def test_submit_with_no_similar_hits_records_zero_and_null_score(
    client, db_session, auth_headers
):
    """FAILURE CAUGHT: ``hits[0]`` on an empty list (a 500 on every novel
    request), or ``top_score`` defaulted to 0 instead of null."""
    sp = await _sp(db_session)
    category = await _category(db_session)

    r = await client.post(
        URL, json=_body(category, "Zqxv jkwp"), headers=auth_headers(str(sp.id), "provider")
    )

    assert r.status_code == 201, r.text
    (event,) = await _events(db_session, sp)
    assert event.payload["shown_hits"] == 0
    assert event.payload["top_score"] is None


@pytest.mark.parametrize("case", ["banned", "quota", "category", "duplicate"])
async def test_refused_submit_writes_no_event(client, db_session, auth_headers, case):
    """FAILURE CAUGHT: the event recorded before a refusal (423 / 429 / 422 /
    409), so refused attempts count as submissions in the hit rate."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    expected = {"banned": 423, "quota": 429, "category": 422, "duplicate": 409}[case]
    if case == "banned":
        await _ban(db_session, sp, datetime.now(UTC) + timedelta(days=3))
    elif case == "quota":
        await _pending(db_session, sp, category, n=MAX_PENDING_REQUESTS)
    elif case == "category":
        await _category(db_session, parent=category)
    else:
        await _service(db_session, category, "Window cleaning")

    r = await client.post(
        URL, json=_body(category, "Window cleaning"), headers=auth_headers(str(sp.id), "provider")
    )

    assert r.status_code == expected, r.text
    assert await _events(db_session, sp) == []
