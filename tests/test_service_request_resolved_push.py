"""SVC-439: an admin's resolution pushes the SP, after the commit, best effort.

Two halves. The routes: each of the 3 admin resolution routes enqueues the task
once, only after its commit, never for a deactivated SP, and a broker error
doesn't fail the saved resolution. ``.delay`` is patched at its source module,
which is where the route's lazy import resolves. The task: real rows, committed
(it reads on its own sync connection), FCM patched in the task module. The
upsert plan is in the PR body.
"""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from firebase_admin import messaging as fcm_messaging
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from app.config import get_settings
from app.models.category import Category
from app.models.provider_profile import ProviderProfile
from app.models.service import Service
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.models.user import User
from app.tasks import notification_tasks as nt
from app.tasks.notification_tasks import (
    PROVIDER_PUSH_TRANSLATIONS,
    send_service_request_resolved_notification,
)
from tests.conftest import TEST_DATABASE_URL
from tests.factories.user_factory import UserFactory
from tests.test_admin_console_auth import _admin, _session
from tests.test_admin_service_request_approve import _body as _approve_body
from tests.test_admin_service_requests import _category, _request, _service, _sp, _tag

A = "/api/v1/admin/service-requests"
DELAY = "app.tasks.notification_tasks.send_service_request_resolved_notification.delay"
REASON = "We already list this under Deep cleaning"
S = ServiceRequestStatus


@pytest.fixture(autouse=True)
def i18n_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "I18N_MODE", "on")
    monkeypatch.setattr(get_settings(), "I18N_TESTER_PHONES", "")


async def _setup(db):
    """An admin (``_admin`` commits), an SP with one PENDING request, and an
    active service an admin could recommend."""
    admin = await _admin(db)
    sp, category = await _sp(db), await _category(db)
    request = await _request(db, sp, category)
    suggestion = await _service(db, category, f"Suggested {_tag()}")
    await db.commit()
    return admin, sp, category, request, suggestion


def _resolve(client, admin, kind, request, category, suggestion):
    body = {
        "reject": {"reason": REASON},
        "reject-with-recommendation": {"recommended_service_id": str(suggestion.id)},
        "approve": _approve_body(category),
    }[kind]
    return client.post(f"{A}/{request.id}/{kind}", headers=_session(admin), json=body)


ROUTES = ["reject", "reject-with-recommendation", "approve"]


# -- the routes -------------------------------------------------------------------


@pytest.mark.parametrize("kind", ROUTES)
async def test_each_resolution_route_enqueues_once_after_commit(client, db_session, kind):
    """FAILURE CAUGHT: a resolution route that forgets the push, or enqueues it
    with the wrong id (the tap couldn't find the row)."""
    admin, _, category, request, suggestion = await _setup(db_session)

    with patch(DELAY) as delay:
        r = await _resolve(client, admin, kind, request, category, suggestion)

    assert r.status_code == 200, r.text
    delay.assert_called_once_with(service_request_id=str(request.id))


@pytest.mark.parametrize("kind", ROUTES)
async def test_a_failing_commit_enqueues_nothing(client, db_session, monkeypatch, kind):
    """FAILURE CAUGHT: the enqueue moved above ``await db.commit()``, so a worker
    could push about a resolution that was rolled back."""
    admin, _, category, request, suggestion = await _setup(db_session)
    monkeypatch.setattr(db_session, "commit", AsyncMock(side_effect=RuntimeError("db down")))

    with patch(DELAY) as delay:
        try:
            r = await _resolve(client, admin, kind, request, category, suggestion)
            assert r.status_code >= 500
        except RuntimeError:
            pass  # the transport re-raised the app's exception

    delay.assert_not_called()


async def test_a_broker_error_doesnt_fail_the_resolution(client, db_session):
    """FAILURE CAUGHT: the enqueue not wrapped, so a broker outage 500s a
    resolution that is already saved."""
    admin, _, category, request, suggestion = await _setup(db_session)

    with patch(DELAY, side_effect=ConnectionError("broker down")):
        r = await _resolve(client, admin, "reject", request, category, suggestion)

    assert r.status_code == 200, r.text
    status = await db_session.scalar(
        select(ServiceRequest.status)
        .where(ServiceRequest.id == request.id)
        .execution_options(populate_existing=True)
    )
    assert status == S.REJECTED_WITH_REASON.value


@pytest.mark.parametrize("kind", ROUTES)
async def test_no_push_enqueued_for_a_deactivated_sp(client, db_session, kind):
    """FAILURE CAUGHT: the sp_account_active guard dropped, so a deactivated
    account is pushed about a request."""
    admin, sp, category, request, suggestion = await _setup(db_session)
    sp.is_active = False
    await db_session.commit()

    with patch(DELAY) as delay:
        r = await _resolve(client, admin, kind, request, category, suggestion)

    assert r.status_code == 200, r.text
    delay.assert_not_called()


# -- the task ---------------------------------------------------------------------


@pytest.fixture
async def resolved(db_session):
    """Build committed rows: an SP with a token, a category, a created and a
    recommended service. Cleans them up after."""
    made: dict = {}

    async def _make(status: S, *, token="live-token", language=None):
        sp = await UserFactory.create(db_session, role="provider", fcm_token=token)
        sp.preferred_language = language
        db_session.add(ProviderProfile(user_id=sp.id))
        category = await _category(db_session)
        created = await _service(db_session, category, f"Balcony grill painting {_tag()}")
        alt = await _service(db_session, category, f"Grill painting {_tag()}")
        request = await _request(
            db_session,
            sp,
            category,
            "Balcony grill paint",
            status=status,
            rejection_reason=REASON if status != S.APPROVED else None,
            created_service_id=created.id if status == S.APPROVED else None,
            recommended_service_id=alt.id if status == S.REJECTED_WITH_RECOMMENDATION else None,
            resolved_at=datetime.now(UTC),
        )
        await db_session.commit()
        made.update(sp=sp, category=category, services=[created, alt], request=request)
        return sp, request, created, alt

    yield _make

    if made:
        await db_session.execute(
            delete(ServiceRequest).where(ServiceRequest.id == made["request"].id)
        )
        ids = [s.id for s in made["services"]]
        await db_session.execute(delete(Service).where(Service.id.in_(ids)))
        await db_session.execute(delete(Category).where(Category.id == made["category"].id))
        await db_session.execute(
            delete(ProviderProfile).where(ProviderProfile.user_id == made["sp"].id)
        )
        await db_session.execute(delete(User).where(User.id == made["sp"].id))
        await db_session.commit()


def _run(request_id, side_effect=None) -> list[dict]:
    """Run the real task. Returns the keyword arguments of every push."""
    engine = create_engine(
        TEST_DATABASE_URL.replace("postgresql+asyncpg://", "postgresql+psycopg2://")
    )
    sent: list[dict] = []

    def _send(**kwargs):
        sent.append(kwargs)
        if side_effect:
            raise side_effect

    with (
        patch("app.database.SyncSessionLocal", sessionmaker(bind=engine)),
        patch.object(nt, "send_push_notification", side_effect=_send),
    ):
        send_service_request_resolved_notification(service_request_id=str(request_id))
    engine.dispose()
    return sent


@pytest.mark.parametrize(
    ("status", "key", "title"),
    [
        (S.APPROVED, "service_request_approved", "Service request approved"),
        (S.REJECTED_WITH_REASON, "service_request_rejected", "Service request not approved"),
        (S.REJECTED_WITH_RECOMMENDATION, "service_request_recommended", "Try a similar service"),
    ],
)
async def test_task_sends_key_title_body_and_data_per_status(resolved, status, key, title):
    """FAILURE CAUGHT: the wrong template for a status, names not filled
    (approved names the created service, recommended names the alternative), or
    data without service_request_id (the tap can't focus the row)."""
    _, request, created, alt = await resolved(status)

    [push] = _run(request.id)

    assert push["token"] == "live-token"
    assert push["title"] == title
    assert push["data"] == {
        "type": "service_request",
        "event": key,
        "service_request_id": str(request.id),
    }
    expected = {
        S.APPROVED: f"Great news — {created.name} is live! Tap to set your price.",
        S.REJECTED_WITH_REASON: "Balcony grill paint wasn't approved. Reason inside.",
        S.REJECTED_WITH_RECOMMENDATION: (
            f"Balcony grill paint wasn't approved — admin suggests {alt.name}. Tap to adopt."
        ),
    }[status]
    assert push["body"] == expected


@pytest.mark.parametrize("status", [S.REJECTED_WITH_REASON, S.REJECTED_WITH_RECOMMENDATION])
async def test_task_body_never_contains_the_rejection_reason(resolved, status):
    """FAILURE CAUGHT: the reason added to the copy; this shows on a lock screen
    (SVC-444's rule)."""
    _, request, _, _ = await resolved(status)

    assert REASON not in repr(_run(request.id))


@pytest.mark.parametrize("language", ["hi", "mr"])
async def test_task_is_in_the_sps_language(resolved, language):
    """FAILURE CAUGHT: the hi / mr keys missing or misnamed, so an SP who picked
    their language gets English or a KeyError."""
    _, request, _, alt = await resolved(S.REJECTED_WITH_RECOMMENDATION, language=language)

    [push] = _run(request.id)

    copy = PROVIDER_PUSH_TRANSLATIONS[language]["service_request_recommended"]
    assert push["title"] == copy["title"]
    assert push["body"] == copy["body"].format(service="Balcony grill paint", alt=alt.name)


async def test_task_no_token_or_pending_sends_nothing(resolved, db_session):
    """FAILURE CAUGHT: a send attempted with no token, or a push about a request
    that is still PENDING."""
    _, no_token, _, _ = await resolved(S.APPROVED, token=None)
    assert _run(no_token.id) == []

    no_token.status = S.PENDING.value
    await db_session.commit()
    sp = await db_session.get(User, no_token.sp_id)
    sp.fcm_token = "live-token"
    await db_session.commit()
    assert _run(no_token.id) == []
    assert _run("00000000-0000-0000-0000-000000000000") == []


async def test_task_dead_token_is_cleared(resolved, db_session):
    """FAILURE CAUGHT: the dead-token branch missing, so we keep sending to a
    token FCM says is gone."""
    sp, request, _, _ = await resolved(S.REJECTED_WITH_REASON, token="dead-token")

    _run(request.id, side_effect=fcm_messaging.UnregisteredError("token expired"))

    token = await db_session.scalar(select(User.fcm_token).where(User.id == sp.id))
    assert token is None
