"""SVC-542: photos and videos of services and categories.

Upload: the admin asks for a presigned PUT (``upload_url``), the browser PUTs
the file straight to S3 under ``catalog-media/{owner}/{owner_id}/``, then the
admin registers the key (``register``), which checks the stored object before
inserting the row. Videos are too big to stream through App Runner, hence the
direct upload.

Rules:

- image: ``image/jpeg``, ``image/png``, ``image/webp``, up to 5 MB; video:
  ``video/mp4``, up to 60 MB. Checked on the request at ``upload_url`` and on
  the stored object at ``register`` (a presigned PUT can't cap the size). A
  refused stored object is deleted, best-effort: the prefix is public-read.
- At most ``MAX_ACTIVE_MEDIA`` active items per owner, checked at
  ``upload_url``, ``register`` and a PATCH that switches one back on. The
  writes lock the owner row, so two registers can't both take the 20th place.
- The cover is the active image with the lowest ``sort_order``.
- A delete removes the row, then (after commit, best-effort) the S3 objects,
  but only under ``catalog-media/``: a row copied from the old ``services``
  columns may name a file those columns still serve to older app versions.

Every write records one ``admin_actions`` row (``media.*``), in the same
transaction.
"""

import asyncio
import logging
import uuid

from fastapi import status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import call_after_commit
from app.exceptions import AppException, ServiceNotFound
from app.models.catalog_media import CatalogMedia
from app.models.category import Category
from app.models.service import Service
from app.schemas.catalog_media import (
    AdminCatalogMediaRow,
    CatalogMediaPublic,
    MediaCreate,
    MediaOrder,
    MediaUpdate,
    MediaUploadUrl,
    MediaUploadUrlRequest,
)
from app.services.admin_audit import AuditActor, audit_admin_action, snapshot
from app.services.admin_catalog_service import CatalogInvalid, CategoryNotFound
from app.utils import storage

logger = logging.getLogger(__name__)

MB = 1024 * 1024
KEY_ROOT = "catalog-media/"
# kind -> (content type -> file extension, max bytes)
ALLOWED_MEDIA: dict[str, tuple[dict[str, str], int]] = {
    "image": ({"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}, 5 * MB),
    "video": ({"video/mp4": "mp4"}, 60 * MB),
}
MAX_ACTIVE_MEDIA = 20
UPLOAD_URL_TTL_SECONDS = 900


# -- errors ---------------------------------------------------------------------


def _media_error(message: str, code: str, field: str | None = None, **details) -> AppException:
    if field is not None:
        details["field"] = field
    return AppException(
        message,
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        code=code,
        details=details or None,
    )


class MediaNotFound(AppException):
    def __init__(self):
        super().__init__(
            "Media not found", status_code=status.HTTP_404_NOT_FOUND, code="MEDIA_NOT_FOUND"
        )


class MediaAlreadyRegistered(AppException):
    def __init__(self, field: str):
        super().__init__(
            "This file is already registered",
            status_code=status.HTTP_409_CONFLICT,
            code="MEDIA_ALREADY_REGISTERED",
            details={"field": field},
        )


def _limit_reached() -> AppException:
    return _media_error(
        f"At most {MAX_ACTIVE_MEDIA} active photos and videos each",
        "MEDIA_LIMIT_REACHED",
        limit=MAX_ACTIVE_MEDIA,
    )


# -- pure helpers -----------------------------------------------------------------


def owner_prefix(owner: str, owner_id: uuid.UUID) -> str:
    return f"{KEY_ROOT}{owner}/{owner_id}/"


def _owner_column(owner: str):
    return CatalogMedia.service_id if owner == "service" else CatalogMedia.category_id


def _media_type(content_type: str | None) -> str:
    """``image/JPEG; charset=x`` -> ``image/jpeg``."""
    return (content_type or "").split(";")[0].strip().lower()


def check_media(kind: str, content_type: str | None, size_bytes: int | None, field: str) -> None:
    """422 ``MEDIA_TYPE_NOT_ALLOWED`` / ``MEDIA_TOO_LARGE`` per ``ALLOWED_MEDIA``."""
    types, max_bytes = ALLOWED_MEDIA[kind]
    if _media_type(content_type) not in types:
        raise _media_error(
            f"A {kind} must be one of {', '.join(types)}",
            "MEDIA_TYPE_NOT_ALLOWED",
            field,
            allowed=list(types),
        )
    if size_bytes is None or size_bytes > max_bytes:
        raise _media_error(
            f"A {kind} can be at most {max_bytes // MB} MB",
            "MEDIA_TOO_LARGE",
            field,
            max_bytes=max_bytes,
        )


def _check_key(key: str, prefix: str, field: str) -> None:
    """The key must name a file in this owner's folder, and nothing else."""
    if not key.startswith(prefix) or len(key) == len(prefix) or ".." in key:
        raise _media_error(
            "The file must be uploaded for this service or category", "MEDIA_KEY_INVALID", field
        )


def delete_catalog_objects(keys: list[str]) -> None:
    """Best-effort S3 delete of our own catalogue files; failures are logged."""
    for key in keys:
        if not key or not key.startswith(KEY_ROOT):
            continue
        try:
            storage.delete_file(key)
        except Exception:
            logger.warning("catalog_media.s3_delete_failed key=%s", key, exc_info=True)


# -- reads ------------------------------------------------------------------------


async def media_for(
    db: AsyncSession, owner: str, owner_ids: list[uuid.UUID], *, cover_only: bool
) -> dict[uuid.UUID, list[CatalogMediaPublic]]:
    """Active media for many owners in one query, in ``sort_order``.

    ``cover_only``: just the active image with the lowest ``sort_order`` per
    owner (list routes); else every active item (detail routes). Owners with
    none are absent from the dict.
    """
    if not owner_ids:
        return {}
    column = _owner_column(owner)
    stmt = select(CatalogMedia).where(column.in_(owner_ids), CatalogMedia.is_active.is_(True))
    if cover_only:
        stmt = (
            stmt.where(CatalogMedia.kind == "image")
            .distinct(column)
            .order_by(column, CatalogMedia.sort_order, CatalogMedia.id)
        )
    else:
        stmt = stmt.order_by(column, CatalogMedia.sort_order, CatalogMedia.id)
    found: dict[uuid.UUID, list[CatalogMediaPublic]] = {}
    for row in (await db.scalars(stmt)).all():
        found.setdefault(row.owner_id, []).append(CatalogMediaPublic.model_validate(row))
    return found


async def admin_media(db: AsyncSession, owner: str, owner_id: uuid.UUID) -> list[CatalogMedia]:
    """Every item of one owner, active or not, in ``sort_order``."""
    return list(
        (
            await db.scalars(
                select(CatalogMedia)
                .where(_owner_column(owner) == owner_id)
                .order_by(CatalogMedia.sort_order, CatalogMedia.id)
            )
        ).all()
    )


def _rows(rows: list[CatalogMedia]) -> list[AdminCatalogMediaRow]:
    return [AdminCatalogMediaRow.model_validate(r) for r in rows]


# -- writes -----------------------------------------------------------------------


class CatalogMediaService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def upload_url(self, actor: AuditActor, body: MediaUploadUrlRequest) -> MediaUploadUrl:
        """A presigned PUT for a new file of this owner. Writes no media row;
        the audit row records who was handed the upload."""
        check_media(body.kind, body.content_type, body.size_bytes, "content_type")
        await self._lock_owner(body.owner, body.owner_id)
        if await self._active_count(body.owner, body.owner_id) >= MAX_ACTIVE_MEDIA:
            raise _limit_reached()
        content_type = _media_type(body.content_type)
        extension = ALLOWED_MEDIA[body.kind][0][content_type]
        key = f"{owner_prefix(body.owner, body.owner_id)}{uuid.uuid4().hex}.{extension}"
        upload_url = storage.generate_presigned_put(key, content_type, UPLOAD_URL_TTL_SECONDS)
        await audit_admin_action(
            self.db,
            actor,
            action="media.upload_url",
            target_type=body.owner,
            target_id=body.owner_id,
            details={
                "kind": body.kind,
                "content_type": content_type,
                "size_bytes": body.size_bytes,
                "s3_key": key,
            },
        )
        return MediaUploadUrl(
            upload_url=upload_url,
            s3_key=key,
            public_url=storage.public_url(key),
            expires_in=UPLOAD_URL_TTL_SECONDS,
        )

    async def register(self, actor: AuditActor, body: MediaCreate) -> AdminCatalogMediaRow:
        """Insert the row for an uploaded file, after ``sort_order`` max + 1."""
        if body.kind == "image":
            for field in ("poster_s3_key", "duration_seconds"):
                if getattr(body, field) is not None:
                    raise CatalogInvalid(field, f"Only a video has {field}")
        prefix = owner_prefix(body.owner, body.owner_id)
        _check_key(body.s3_key, prefix, "s3_key")
        if body.poster_s3_key is not None:
            _check_key(body.poster_s3_key, prefix, "poster_s3_key")
        await self._lock_owner(body.owner, body.owner_id)
        await self._refuse_registered(body.s3_key, "s3_key")
        if body.poster_s3_key is not None:
            await self._refuse_registered(body.poster_s3_key, "poster_s3_key")

        files = [(body.s3_key, body.kind, "s3_key")]
        if body.poster_s3_key is not None:
            files.append((body.poster_s3_key, "image", "poster_s3_key"))
        heads = []
        for key, _, field in files:
            # boto3 is sync: off the event loop, like the photo uploads.
            head = await asyncio.to_thread(storage.object_head, key)
            if head is None:
                raise _media_error("Upload the file first", "MEDIA_NOT_UPLOADED", field)
            heads.append(head)
        uploaded = [key for key, _, _ in files]
        try:
            for (_, kind, field), head in zip(files, heads, strict=True):
                check_media(kind, head.get("ContentType"), head.get("ContentLength"), field)
            if await self._active_count(body.owner, body.owner_id) >= MAX_ACTIVE_MEDIA:
                raise _limit_reached()
        except AppException:
            # catalog-media/* is public-read: don't leave a refused file there.
            await asyncio.to_thread(delete_catalog_objects, uploaded)
            raise

        last = await self.db.scalar(
            select(func.max(CatalogMedia.sort_order)).where(
                _owner_column(body.owner) == body.owner_id
            )
        )
        row = CatalogMedia(
            id=uuid.uuid4(),
            service_id=body.owner_id if body.owner == "service" else None,
            category_id=body.owner_id if body.owner == "category" else None,
            kind=body.kind,
            url=storage.public_url(body.s3_key),
            s3_key=body.s3_key,
            poster_url=storage.public_url(body.poster_s3_key) if body.poster_s3_key else None,
            poster_s3_key=body.poster_s3_key,
            alt_text=_alt_text(body.alt_text),
            width=body.width,
            height=body.height,
            duration_seconds=body.duration_seconds,
            sort_order=0 if last is None else last + 1,
            is_active=True,
        )
        self.db.add(row)
        await self.db.flush()
        await self.db.refresh(row)
        await audit_admin_action(
            self.db,
            actor,
            action="media.create",
            target_type="catalog_media",
            target_id=row.id,
            after=snapshot("catalog_media", row),
        )
        return AdminCatalogMediaRow.model_validate(row)

    async def update(
        self, actor: AuditActor, media_id: uuid.UUID, body: MediaUpdate
    ) -> AdminCatalogMediaRow:
        """Change ``alt_text`` and/or ``is_active``. A save that changes nothing
        is a 200 with no audit row."""
        sent = body.model_dump(exclude_unset=True)
        if "is_active" in sent and sent["is_active"] is None:
            raise CatalogInvalid("is_active", "is_active can't be null")
        row = await self._locked_media(media_id)
        changes = {}
        if "alt_text" in sent and _alt_text(sent["alt_text"]) != row.alt_text:
            changes["alt_text"] = _alt_text(sent["alt_text"])
        if "is_active" in sent and sent["is_active"] != row.is_active:
            changes["is_active"] = sent["is_active"]
        if not changes:
            return AdminCatalogMediaRow.model_validate(row)
        if changes.get("is_active") is True:
            if await self._active_count(row.owner, row.owner_id) >= MAX_ACTIVE_MEDIA:
                raise _limit_reached()
        before = {field: getattr(row, field) for field in changes}
        for field, value in changes.items():
            setattr(row, field, value)
        await self.db.flush()
        await self.db.refresh(row)
        await audit_admin_action(
            self.db,
            actor,
            action="media.update",
            target_type="catalog_media",
            target_id=row.id,
            before=before,
            after=changes,
        )
        return AdminCatalogMediaRow.model_validate(row)

    async def reorder(self, actor: AuditActor, body: MediaOrder) -> list[AdminCatalogMediaRow]:
        """``sort_order`` 0..n-1 in the order sent. ``ids`` must be exactly the
        owner's items, active or not, each once; else 422
        ``MEDIA_ORDER_MISMATCH``. The same order is a 200 with no audit row."""
        await self._lock_owner(body.owner, body.owner_id)
        rows = await admin_media(self.db, body.owner, body.owner_id)
        current = [r.id for r in rows]
        if len(body.ids) != len(set(body.ids)) or set(body.ids) != set(current):
            raise _media_error(
                "Send every photo and video of this service or category exactly once",
                "MEDIA_ORDER_MISMATCH",
                "ids",
            )
        by_id = {r.id: r for r in rows}
        if body.ids == current and all(r.sort_order == i for i, r in enumerate(rows)):
            return _rows(rows)
        for i, media_id in enumerate(body.ids):
            by_id[media_id].sort_order = i
        await self.db.flush()
        # Re-read: the flush expired updated_at, which can't load lazily here.
        rows = await admin_media(self.db, body.owner, body.owner_id)
        await audit_admin_action(
            self.db,
            actor,
            action="media.reorder",
            target_type=body.owner,
            target_id=body.owner_id,
            before={"order": [str(i) for i in current]},
            after={"order": [str(i) for i in body.ids]},
        )
        return _rows(rows)

    async def delete(self, actor: AuditActor, media_id: uuid.UUID) -> None:
        """Delete the row; after commit, its files under ``catalog-media/``."""
        row = await self._locked_media(media_id)
        before = snapshot("catalog_media", row)
        keys = [k for k in (row.s3_key, row.poster_s3_key) if k]
        await self.db.delete(row)
        await self.db.flush()
        await audit_admin_action(
            self.db,
            actor,
            action="media.delete",
            target_type="catalog_media",
            target_id=media_id,
            before=before,
        )
        call_after_commit(self.db, lambda: delete_catalog_objects(keys))

    # -- helpers ------------------------------------------------------------------

    async def _lock_owner(self, owner: str, owner_id: uuid.UUID) -> None:
        """Lock the service or category row; 404 when there is none. Every
        media write of an owner takes this lock first."""
        model = Service if owner == "service" else Category
        found = await self.db.scalar(select(model.id).where(model.id == owner_id).with_for_update())
        if found is None:
            raise ServiceNotFound(owner_id) if owner == "service" else CategoryNotFound()

    async def _locked_media(self, media_id: uuid.UUID) -> CatalogMedia:
        row = await self.db.get(CatalogMedia, media_id)
        if row is None:
            raise MediaNotFound()
        await self._lock_owner(row.owner, row.owner_id)
        # Re-read under the owner lock.
        row = await self.db.get(CatalogMedia, media_id, populate_existing=True)
        if row is None:
            raise MediaNotFound()
        return row

    async def _active_count(self, owner: str, owner_id: uuid.UUID) -> int:
        return await self.db.scalar(
            select(func.count()).where(
                _owner_column(owner) == owner_id, CatalogMedia.is_active.is_(True)
            )
        )

    async def _refuse_registered(self, key: str, field: str) -> None:
        taken = await self.db.scalar(
            select(func.count()).where(
                (CatalogMedia.s3_key == key) | (CatalogMedia.poster_s3_key == key)
            )
        )
        if taken:
            raise MediaAlreadyRegistered(field)


def _alt_text(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip() or None
