"""
SVC-542: catalogue photos and videos (/admin/catalog/media*, and ``media`` on
the catalogue reads).

S3 is faked at ``app.utils.storage._get_client``, so the real
``generate_presigned_put`` / ``object_head`` / ``delete_file`` run against a fake
boto client: the 403/404 mapping and the signed Content-Type are exercised, not
patched out. Every other part (Postgres, the owner lock, the CHECKs) is real.

Each test names the failure it catches.
"""

import uuid
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import delete, event, select
from sqlalchemy.exc import IntegrityError

from app.models.admin_action import AdminAction
from app.models.catalog_media import CatalogMedia
from app.models.category import Category
from app.models.service import Service
from app.utils import storage
from tests.test_admin_catalog import _cat, _svc
from tests.test_admin_console_auth import _admin, _session

V1 = "/api/v1"
M = f"{V1}/admin/catalog/media"
BUCKET = "test-bucket"
MB = 1024 * 1024


class FakeS3:
    """The boto client calls the storage helpers make, over an in-memory bucket.

    A missing key answers ``head_object`` with ``missing_code`` (403 by default,
    what the App Runner role without ListBucket gets).
    """

    def __init__(self):
        self.objects: dict[str, tuple[str, int]] = {}
        self.missing_code = "403"
        self.deleted: list[str] = []
        self.delete_error: Exception | None = None
        self.client = MagicMock()
        self.client.generate_presigned_url.side_effect = (
            lambda ClientMethod, Params, ExpiresIn: f"https://signed.example/{Params['Key']}"
        )
        self.client.head_object.side_effect = self._head
        self.client.delete_object.side_effect = self._delete

    def put(self, key: str, content_type: str = "image/jpeg", size: int = 1000) -> str:
        self.objects[key] = (content_type, size)
        return key

    def _head(self, Bucket, Key):
        assert Bucket == BUCKET
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": self.missing_code}}, "HeadObject")
        content_type, size = self.objects[Key]
        return {"ContentType": content_type, "ContentLength": size}

    def _delete(self, Bucket, Key):
        self.deleted.append(Key)
        if self.delete_error is not None:
            raise self.delete_error
        self.objects.pop(Key, None)


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(storage, "_get_client", lambda: fake.client)
    monkeypatch.setattr(storage.settings, "S3_BUCKET_NAME", BUCKET)
    monkeypatch.setattr(storage.settings, "S3_ENDPOINT_URL", "")
    return fake


def _key(owner: str, owner_id, name: str = None, ext: str = "jpg") -> str:
    return f"catalog-media/{owner}/{owner_id}/{name or uuid.uuid4().hex}.{ext}"


def _url(key: str) -> str:
    return f"https://{BUCKET}.s3.amazonaws.com/{key}"


async def _service(db) -> Service:
    return await _svc(db, await _cat(db))


async def _media(
    db, owner, *, kind="image", sort_order=0, is_active=True, key=None, poster_key=None
) -> CatalogMedia:
    owner_type = "service" if isinstance(owner, Service) else "category"
    key = key or _key(owner_type, owner.id)
    row = CatalogMedia(
        service_id=owner.id if owner_type == "service" else None,
        category_id=owner.id if owner_type == "category" else None,
        kind=kind,
        url=_url(key),
        s3_key=key,
        poster_s3_key=poster_key,
        poster_url=_url(poster_key) if poster_key else None,
        sort_order=sort_order,
        is_active=is_active,
    )
    db.add(row)
    await db.flush()
    return row


async def _audit_rows(db, admin) -> list[AdminAction]:
    return list(
        (
            await db.scalars(
                select(AdminAction)
                .where(AdminAction.admin_user_id == admin.id)
                .order_by(AdminAction.created_at)
            )
        ).all()
    )


def _upload_body(owner_id, kind="image", content_type="image/jpeg", size=1000, owner="service"):
    return {
        "owner": owner,
        "owner_id": str(owner_id),
        "kind": kind,
        "content_type": content_type,
        "size_bytes": size,
    }


def _register_body(owner_id, key, kind="image", owner="service", **extra):
    return {"owner": owner, "owner_id": str(owner_id), "kind": kind, "s3_key": key, **extra}


# ---------------------------------------------------------------------------
# upload-url
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "content_type", "size", "code"),
    [
        ("image", "image/gif", 1000, "MEDIA_TYPE_NOT_ALLOWED"),
        ("image", "video/mp4", 1000, "MEDIA_TYPE_NOT_ALLOWED"),
        ("video", "image/jpeg", 1000, "MEDIA_TYPE_NOT_ALLOWED"),
        ("video", "video/quicktime", 1000, "MEDIA_TYPE_NOT_ALLOWED"),
        ("image", "image/jpeg", 5 * MB + 1, "MEDIA_TOO_LARGE"),
        ("video", "video/mp4", 60 * MB + 1, "MEDIA_TOO_LARGE"),
        ("image", "image/webp", 5 * MB, None),
        ("video", "video/mp4", 60 * MB, None),
    ],
)
async def test_upload_url_checks_type_and_size_per_kind(
    client, db_session, s3, kind, content_type, size, code
):
    """FAILURE CAUGHT: the image / video tables swapped, or a cap off by a unit
    or by one byte, so a 60 MB image or a gif gets a signed upload, or a file
    exactly at the cap is refused. A refusal writes no audit row."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    r = await client.post(
        f"{M}/upload-url",
        headers=_session(admin),
        json=_upload_body(service.id, kind, content_type, size),
    )
    if code is None:
        assert r.status_code == 200, r.text
    else:
        assert r.status_code == 422, r.text
        assert r.json()["code"] == code
        assert await _audit_rows(db_session, admin) == []
        s3.client.generate_presigned_url.assert_not_called()


async def test_upload_url_refuses_the_21st_active_item(client, db_session, s3):
    """FAILURE CAUGHT: the limit counts inactive items (a hidden photo blocks a
    new one) or uses > instead of >= (a 21st gets through)."""
    admin = await _admin(db_session)
    full, roomy = await _service(db_session), await _service(db_session)
    for i in range(20):
        await _media(db_session, full, sort_order=i)
    for i in range(19):
        await _media(db_session, roomy, sort_order=i)
    for i in range(5):
        await _media(db_session, roomy, sort_order=19 + i, is_active=False)

    r = await client.post(f"{M}/upload-url", headers=_session(admin), json=_upload_body(full.id))
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "MEDIA_LIMIT_REACHED"
    r = await client.post(f"{M}/upload-url", headers=_session(admin), json=_upload_body(roomy.id))
    assert r.status_code == 200, r.text


async def test_upload_url_signs_the_content_type_under_the_owners_folder(client, db_session, s3):
    """FAILURE CAUGHT: a presign without ContentType (S3 would then accept any
    file type), a key outside ``catalog-media/{owner}/{id}/`` or with the
    client's extension, or no audit row of who was handed the upload."""
    admin = await _admin(db_session)
    category = await _cat(db_session)
    r = await client.post(
        f"{M}/upload-url",
        headers=_session(admin),
        json=_upload_body(category.id, content_type="Image/PNG", owner="category"),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    key = body["s3_key"]
    assert key.startswith(f"catalog-media/category/{category.id}/") and key.endswith(".png")
    assert body["public_url"] == _url(key)
    assert body["expires_in"] == 900
    s3.client.generate_presigned_url.assert_called_once_with(
        ClientMethod="put_object",
        Params={"Bucket": BUCKET, "Key": key, "ContentType": "image/png"},
        ExpiresIn=900,
    )
    [row] = await _audit_rows(db_session, admin)
    assert (row.action, row.target_type, row.target_id) == (
        "media.upload_url",
        "category",
        str(category.id),
    )
    assert row.details["s3_key"] == key


async def test_upload_url_for_an_unknown_owner_is_a_404(client, db_session, s3):
    """FAILURE CAUGHT: a signed upload for an owner that doesn't exist, leaving
    a public file nothing can register."""
    admin = await _admin(db_session)
    for owner, code in (("service", "SERVICE_NOT_FOUND"), ("category", "CATEGORY_NOT_FOUND")):
        r = await client.post(
            f"{M}/upload-url",
            headers=_session(admin),
            json=_upload_body(uuid.uuid4(), owner=owner),
        )
        assert r.status_code == 404, r.text
        assert r.json()["code"] == code


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------


async def test_register_refuses_a_key_outside_the_owners_folder(client, db_session, s3):
    """FAILURE CAUGHT: the prefix check dropped or loosened, so an admin can
    publish another service's file, a ``kyc/`` Aadhaar scan or a ``..`` path as
    this service's media. S3 isn't even asked."""
    admin = await _admin(db_session)
    service, other = await _service(db_session), await _service(db_session)
    bad = [
        s3.put(_key("service", other.id)),
        s3.put(_key("category", service.id)),
        s3.put(f"kyc/{service.id}/aadhaar.jpg"),
        s3.put(f"catalog-media/service/{service.id}/../{other.id}/x.jpg"),
        f"catalog-media/service/{service.id}/",
    ]
    for key in bad:
        r = await client.post(M, headers=_session(admin), json=_register_body(service.id, key))
        assert r.status_code == 422, (key, r.text)
        assert r.json()["code"] == "MEDIA_KEY_INVALID"
        assert r.json()["details"]["field"] == "s3_key"
    r = await client.post(
        M,
        headers=_session(admin),
        json=_register_body(
            service.id,
            s3.put(_key("service", service.id, ext="mp4"), "video/mp4"),
            kind="video",
            poster_s3_key=s3.put(_key("service", other.id)),
        ),
    )
    assert r.status_code == 422, r.text
    assert r.json()["details"]["field"] == "poster_s3_key"
    s3.client.head_object.assert_not_called()
    assert s3.deleted == []


@pytest.mark.parametrize("missing_code", ["403", "404", "NoSuchKey"])
async def test_register_treats_403_and_404_as_not_uploaded(client, db_session, s3, missing_code):
    """FAILURE CAUGHT: only a 404 is handled. On beta the role has no
    ListBucket, so S3 says 403 for a missing key: that would be a 500 on every
    register before the upload finished, or (worse) a row for a missing file."""
    s3.missing_code = missing_code
    admin = await _admin(db_session)
    service = await _service(db_session)
    r = await client.post(
        M, headers=_session(admin), json=_register_body(service.id, _key("service", service.id))
    )
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "MEDIA_NOT_UPLOADED"
    assert (
        await db_session.scalars(select(CatalogMedia).where(CatalogMedia.service_id == service.id))
    ).all() == []


def test_object_head_raises_any_other_s3_error(s3):
    """FAILURE CAUGHT: a catch-all that reads an S3 outage or a throttle as
    "not uploaded", hiding it behind a 422 the admin can't fix."""
    s3.client.head_object.side_effect = ClientError({"Error": {"Code": "SlowDown"}}, "HeadObject")
    with pytest.raises(ClientError):
        storage.object_head("catalog-media/service/x/y.jpg")


async def test_register_appends_after_the_highest_sort_order(client, db_session, s3):
    """FAILURE CAUGHT: sort_order from the count or 0, so a new photo lands
    ahead of the cover or ties an inactive item. Also: url and audit row."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    await _media(db_session, service, sort_order=0)
    await _media(db_session, service, sort_order=5, is_active=False)
    key = s3.put(_key("service", service.id))
    r = await client.post(
        M,
        headers=_session(admin),
        json=_register_body(service.id, key, alt_text="  Clean sofa  ", width=800, height=600),
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["sort_order"], body["url"], body["alt_text"], body["is_active"]) == (
        6,
        _url(key),
        "Clean sofa",
        True,
    )
    [row] = await _audit_rows(db_session, admin)
    assert (row.action, row.target_type, row.target_id) == (
        "media.create",
        "catalog_media",
        body["id"],
    )
    assert row.after_json["s3_key"] == key


@pytest.mark.parametrize(
    ("stored_type", "stored_size", "code"),
    [("image/gif", 1000, "MEDIA_TYPE_NOT_ALLOWED"), ("image/jpeg", 5 * MB + 1, "MEDIA_TOO_LARGE")],
)
async def test_register_refuses_and_deletes_a_stored_file_breaking_the_rules(
    client, db_session, s3, stored_type, stored_size, code
):
    """FAILURE CAUGHT: register trusting the declared type / size. A presigned
    PUT can't cap the size, so a 50 MB "image" would be served publicly; and a
    refused file left in the public-read folder stays reachable."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    key = s3.put(_key("service", service.id), stored_type, stored_size)
    r = await client.post(M, headers=_session(admin), json=_register_body(service.id, key))
    assert r.status_code == 422, r.text
    assert r.json()["code"] == code
    assert s3.deleted == [key]
    assert await _audit_rows(db_session, admin) == []


async def test_register_rechecks_the_limit_and_deletes_the_refused_file(client, db_session, s3):
    """FAILURE CAUGHT: the limit checked only at upload-url, so two uploads
    started at 19 both register and the owner ends with 21."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    for i in range(20):
        await _media(db_session, service, sort_order=i)
    key = s3.put(_key("service", service.id))
    r = await client.post(M, headers=_session(admin), json=_register_body(service.id, key))
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "MEDIA_LIMIT_REACHED"
    assert s3.deleted == [key]


async def test_register_a_video_with_its_poster(client, db_session, s3):
    """FAILURE CAUGHT: the poster not checked as an image (a video as a
    poster), or its URL not built, so the app shows a blank frame."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    video = s3.put(_key("service", service.id, ext="mp4"), "video/mp4", 40 * MB)
    bad_poster = s3.put(_key("service", service.id, ext="mp4"), "video/mp4", 1000)
    r = await client.post(
        M,
        headers=_session(admin),
        json=_register_body(service.id, video, kind="video", poster_s3_key=bad_poster),
    )
    assert r.status_code == 422, r.text
    assert (r.json()["code"], r.json()["details"]["field"]) == (
        "MEDIA_TYPE_NOT_ALLOWED",
        "poster_s3_key",
    )

    video = s3.put(_key("service", service.id, ext="mp4"), "video/mp4", 40 * MB)
    poster = s3.put(_key("service", service.id))
    r = await client.post(
        M,
        headers=_session(admin),
        json=_register_body(
            service.id, video, kind="video", poster_s3_key=poster, duration_seconds=30
        ),
    )
    assert r.status_code == 201, r.text
    assert (r.json()["poster_url"], r.json()["duration_seconds"]) == (_url(poster), 30)


@pytest.mark.parametrize("field", ["poster_s3_key", "duration_seconds"])
async def test_register_refuses_video_only_fields_on_an_image(client, db_session, s3, field):
    """FAILURE CAUGHT: an image row carrying a poster or a duration the app
    would then treat as a video."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    key = s3.put(_key("service", service.id))
    value = s3.put(_key("service", service.id)) if field == "poster_s3_key" else 10
    r = await client.post(
        M, headers=_session(admin), json=_register_body(service.id, key, **{field: value})
    )
    assert r.status_code == 422, r.text
    assert (r.json()["code"], r.json()["details"]["field"]) == ("CATALOG_INVALID", field)


async def test_register_refuses_a_file_already_registered_and_keeps_it(client, db_session, s3):
    """FAILURE CAUGHT: the same file registered twice; deleting either row
    would then delete the file the other one still shows."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    existing = await _media(db_session, service)
    s3.put(existing.s3_key)
    r = await client.post(
        M, headers=_session(admin), json=_register_body(service.id, existing.s3_key)
    )
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "MEDIA_ALREADY_REGISTERED"
    assert s3.deleted == []


# ---------------------------------------------------------------------------
# order
# ---------------------------------------------------------------------------


async def test_order_needs_exactly_the_owners_items(client, db_session, s3):
    """FAILURE CAUGHT: a subset check instead of set equality, leaving stale
    sort_orders, or moving another owner's item into this list."""
    admin = await _admin(db_session)
    service, other = await _service(db_session), await _service(db_session)
    a = await _media(db_session, service, sort_order=0)
    b = await _media(db_session, service, sort_order=1, is_active=False)
    foreign = await _media(db_session, other)

    for ids in ([a.id], [a.id, b.id, foreign.id], [a.id, a.id, b.id], [a.id, foreign.id]):
        r = await client.put(
            f"{M}/order",
            headers=_session(admin),
            json={"owner": "service", "owner_id": str(service.id), "ids": [str(i) for i in ids]},
        )
        assert r.status_code == 422, (ids, r.text)
        assert r.json()["code"] == "MEDIA_ORDER_MISMATCH"
    assert await _audit_rows(db_session, admin) == []


async def test_order_sets_zero_to_n_and_a_same_order_writes_no_row(client, db_session, s3):
    """FAILURE CAUGHT: sort_order not rewritten as 0..n-1 (gaps from the
    migration or deletes keep the old order), or an unchanged save audited."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    a = await _media(db_session, service, sort_order=0)
    b = await _media(db_session, service, sort_order=4, is_active=False)
    c = await _media(db_session, service, sort_order=9)
    body = {
        "owner": "service",
        "owner_id": str(service.id),
        "ids": [str(c.id), str(a.id), str(b.id)],
    }

    r = await client.put(f"{M}/order", headers=_session(admin), json=body)
    assert r.status_code == 200, r.text
    assert [(m["id"], m["sort_order"]) for m in r.json()] == [
        (str(c.id), 0),
        (str(a.id), 1),
        (str(b.id), 2),
    ]
    r = await client.put(f"{M}/order", headers=_session(admin), json=body)
    assert r.status_code == 200, r.text
    [row] = await _audit_rows(db_session, admin)
    assert (row.action, row.target_type, row.target_id) == (
        "media.reorder",
        "service",
        str(service.id),
    )
    assert row.before_json == {"order": [str(a.id), str(b.id), str(c.id)]}
    assert row.after_json == {"order": body["ids"]}


# ---------------------------------------------------------------------------
# PATCH
# ---------------------------------------------------------------------------


async def test_patch_switching_on_the_21st_is_refused(client, db_session, s3):
    """FAILURE CAUGHT: the 20-item cap bypassed by hiding an item, uploading a
    20th, then switching the hidden one back on."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    for i in range(20):
        await _media(db_session, service, sort_order=i)
    hidden = await _media(db_session, service, sort_order=20, is_active=False)
    r = await client.patch(f"{M}/{hidden.id}", headers=_session(admin), json={"is_active": True})
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "MEDIA_LIMIT_REACHED"
    # Other edits of a hidden item still work at the limit.
    r = await client.patch(
        f"{M}/{hidden.id}", headers=_session(admin), json={"alt_text": "Kept hidden"}
    )
    assert r.status_code == 200, r.text


async def test_patch_records_only_what_changed(client, db_session, s3):
    """FAILURE CAUGHT: an unchanged save audited, a null is_active saved as
    NULL (the column is NOT NULL: a 500), or the audit row holding the whole
    record instead of the change."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    item = await _media(db_session, service)
    r = await client.patch(f"{M}/{item.id}", headers=_session(admin), json={"is_active": True})
    assert r.status_code == 200, r.text
    assert await _audit_rows(db_session, admin) == []

    r = await client.patch(f"{M}/{item.id}", headers=_session(admin), json={"is_active": None})
    assert r.status_code == 422, r.text
    assert r.json()["details"]["field"] == "is_active"

    r = await client.patch(
        f"{M}/{item.id}", headers=_session(admin), json={"alt_text": "Sofa", "is_active": False}
    )
    assert r.status_code == 200, r.text
    [row] = await _audit_rows(db_session, admin)
    assert (row.action, row.before_json, row.after_json) == (
        "media.update",
        {"alt_text": None, "is_active": True},
        {"alt_text": "Sofa", "is_active": False},
    )
    missing = await client.patch(f"{M}/{uuid.uuid4()}", headers=_session(admin), json={})
    assert (missing.status_code, missing.json()["code"]) == (404, "MEDIA_NOT_FOUND")


# ---------------------------------------------------------------------------
# DELETE: these commit for real, so the S3 delete runs as it would in prod
# ---------------------------------------------------------------------------


@pytest.fixture
async def committed_owner(db_session):
    """A service committed for real, dropped afterwards with its media."""
    ids: list[tuple[uuid.UUID, uuid.UUID]] = []
    yield ids
    await db_session.rollback()
    for service_id, category_id in ids:
        await db_session.execute(delete(CatalogMedia).where(CatalogMedia.service_id == service_id))
        await db_session.execute(delete(Service).where(Service.id == service_id))
        await db_session.execute(delete(Category).where(Category.id == category_id))
    await db_session.commit()


async def test_delete_removes_files_after_commit_and_survives_an_s3_failure(
    client, db_session, s3, committed_owner
):
    """FAILURE CAUGHT: files deleted before the row commits (a failed commit
    leaves a row with no file), an S3 error turning a done delete into a 500,
    one failed delete skipping the poster, or a migrated row's file (still
    served by the deprecated banner column) being deleted."""
    admin = await _admin(db_session)
    service = await _service(db_session)
    committed_owner.append((service.id, service.category_id))
    poster = _key("service", service.id)
    video = await _media(
        db_session,
        service,
        kind="video",
        key=_key("service", service.id, ext="mp4"),
        poster_key=poster,
    )
    migrated = await _media(db_session, service, sort_order=1, key="services/banner/old.jpg")
    video_key = video.s3_key
    await db_session.commit()
    s3.delete_error = ClientError({"Error": {"Code": "500"}}, "DeleteObject")

    for item_id in (video.id, migrated.id):
        r = await client.delete(f"{M}/{item_id}", headers=_session(admin))
        assert r.status_code == 204, r.text
    assert s3.deleted == []  # nothing before the commit
    await db_session.commit()

    assert s3.deleted == [video_key, poster]
    left = await db_session.scalars(
        select(CatalogMedia).where(CatalogMedia.service_id == service.id)
    )
    assert left.all() == []
    actions = [a.action for a in await _audit_rows(db_session, admin)]
    assert actions == ["media.delete", "media.delete"]


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


async def test_lists_return_only_the_cover_image(client, db_session):
    """FAILURE CAUGHT: list routes shipping every item (home-page payload), or
    picking a video, an inactive image or the first row by insert order as
    the cover."""
    category = await _cat(db_session)
    service = await _svc(db_session, category)
    videos_only = await _svc(db_session, category)
    await _media(db_session, service, kind="video", sort_order=0)
    await _media(db_session, service, sort_order=1, is_active=False)
    cover = await _media(db_session, service, sort_order=3)
    await _media(db_session, service, sort_order=2, kind="video")
    await _media(db_session, service, sort_order=4)
    await _media(db_session, videos_only, kind="video")
    await _media(db_session, category, sort_order=1)
    category_cover = await _media(db_session, category, sort_order=0)

    r = await client.get(f"{V1}/services", params={"category_id": str(category.id)})
    assert r.status_code == 200, r.text
    media = {s["id"]: s["media"] for s in r.json()}
    assert [m["id"] for m in media[str(service.id)]] == [str(cover.id)]
    assert media[str(videos_only.id)] == []
    assert set(media[str(service.id)][0]) == {
        "id",
        "kind",
        "url",
        "poster_url",
        "alt_text",
        "width",
        "height",
    }

    r = await client.get(f"{V1}/categories")
    [ours] = [c for c in r.json() if c["id"] == str(category.id)]
    assert [m["id"] for m in ours["media"]] == [str(category_cover.id)]


async def test_detail_returns_every_active_item_in_order(client, db_session):
    """FAILURE CAUGHT: inactive items shown to customers, the order taken from
    insert time, or the old banner fields dropped (older app versions read
    them)."""
    service = await _service(db_session)
    service.banner_image_url = "https://cdn.example/banner.jpg"
    late = await _media(db_session, service, sort_order=2)
    await _media(db_session, service, sort_order=1, is_active=False)
    first = await _media(db_session, service, sort_order=0, kind="video")
    r = await client.get(f"{V1}/services/{service.id}")
    assert r.status_code == 200, r.text
    assert [m["id"] for m in r.json()["media"]] == [str(first.id), str(late.id)]
    assert r.json()["banner_image_url"] == "https://cdn.example/banner.jpg"


async def test_lists_load_media_in_one_query(client, db_session):
    """FAILURE CAUGHT: an N+1, one media query per service or category on the
    app's biggest request."""
    category = await _cat(db_session)
    statements: list[str] = []

    def count(conn, cursor, statement, *args):
        if "FROM catalog_media" in statement:
            statements.append(statement)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        per_size = []
        for _ in range(2):
            for _ in range(3):
                await _media(db_session, await _svc(db_session, category))
            await _media(db_session, await _cat(db_session))
            statements.clear()
            await client.get(f"{V1}/services", params={"category_id": str(category.id)})
            await client.get(f"{V1}/categories")
            per_size.append(len(statements))
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert per_size == [2, 2]


async def test_admin_details_include_inactive_items(client, db_session):
    """FAILURE CAUGHT: the admin editor reading the public (active-only) list,
    so a hidden photo can never be found again to switch back on."""
    admin = await _admin(db_session)
    category = await _cat(db_session)
    service = await _svc(db_session, category)
    a = await _media(db_session, service, sort_order=0)
    hidden = await _media(db_session, service, sort_order=1, is_active=False)
    cat_hidden = await _media(db_session, category, is_active=False)

    r = await client.get(f"{V1}/admin/catalog/services/{service.id}", headers=_session(admin))
    assert r.status_code == 200, r.text
    assert [(m["id"], m["is_active"]) for m in r.json()["media"]] == [
        (str(a.id), True),
        (str(hidden.id), False),
    ]
    r = await client.get(f"{V1}/admin/catalog/categories/{category.id}", headers=_session(admin))
    assert [m["id"] for m in r.json()["media"]] == [str(cat_hidden.id)]


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("owners", ["both", "neither"])
async def test_db_refuses_both_owners_or_neither(db_session, owners):
    """FAILURE CAUGHT: ck_catalog_media_one_owner missing from the model or the
    migration, so a row can belong to two owners (shown twice) or to none
    (never shown, never cleaned up)."""
    category = await _cat(db_session)
    service = await _svc(db_session, category)
    row = CatalogMedia(
        service_id=service.id if owners == "both" else None,
        category_id=category.id if owners == "both" else None,
        kind="image",
        url="u",
        s3_key="k",
    )
    savepoint = await db_session.begin_nested()
    db_session.add(row)
    with pytest.raises(IntegrityError, match="ck_catalog_media_one_owner"):
        await db_session.flush()
    await savepoint.rollback()
