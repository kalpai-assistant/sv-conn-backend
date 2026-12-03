"""
Admin team management (SVC-329): find an owner, see their team (removed Pros
included) and invite history, force-remove or reassign a Pro, and the owner
history on the Teams screen. The audit helper itself is ``admin_audit``.

SVC-427 adds the directories: owner filters and the SP page's aggregates, and a
paginated list of every Pro across all owners.

Mutations go through ``TeamService.remove_pro``, the only place a Pro is
deactivated, so the SVC-326 invariant and the active-job refusal hold for
admin actions too. See ``docs/pro-entity/LLD.md``, "Admin team management".
"""

import logging
import re
import uuid
from datetime import datetime, time, timedelta, timezone

from fastapi import status
from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.exceptions import AppException
from app.models.admin_action import TEAM_ACTIONS, AdminAction
from app.models.booking import ACTIVE_JOB_STATUSES, Booking, BookingStatus
from app.models.professional import Professional
from app.models.provider_profile import KYCStatus, ProviderProfile
from app.models.provider_service import ProviderService as ProviderServiceLink
from app.models.provider_team_invite import ProviderTeamInvite
from app.models.review import Review
from app.models.service import Service
from app.models.user import User
from app.schemas.admin_team import (
    AdminActionRow,
    AdminBookingVolume,
    AdminProDetail,
    AdminProListRow,
    AdminProOwner,
    AdminProviderDetail,
    AdminProviderRow,
    AdminProviderService,
    AdminServiceArea,
    AdminTeamPro,
)
from app.services.admin_audit import AuditActor, audit_admin_action, snapshot
from app.services.provider_service import effective_kyc_status, professional_display_name
from app.services.service_request_service import active_sp_ban
from app.services.team_service import ALREADY_ON_TEAM, PRO_NOT_FOUND, TeamService

logger = logging.getLogger(__name__)

SP_NOT_FOUND = "SP_NOT_FOUND"
CANNOT_REASSIGN_SELF = "CANNOT_REASSIGN_SELF"
SAME_SERVICE_PROVIDER = "SAME_SERVICE_PROVIDER"
TARGET_SP_NOT_FOUND = "TARGET_SP_NOT_FOUND"
TARGET_SP_INACTIVE = "TARGET_SP_INACTIVE"
TARGET_SP_KYC_INCOMPLETE = "TARGET_SP_KYC_INCOMPLETE"
USER_INACTIVE = "USER_INACTIVE"

_PHONE_NOISE_RE = re.compile(r"[\s\-()]")

# India has no DST, so a fixed offset is exact (same as provider_service._IST).
_IST = timezone(timedelta(hours=5, minutes=30))
# The SP page's booking volume: this many IST calendar days, today included.
BOOKING_VOLUME_DAYS = 30


def _escape_like(term: str) -> str:
    """Make ``%``, ``_`` and ``\\`` match themselves in an ILIKE pattern."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_patterns(term: str) -> tuple[str, str]:
    """``(text, phone)`` ILIKE patterns for an admin search box. Phones are
    stored as ``+91XXXXXXXXXX`` and matched as a substring with spaces, dashes
    and brackets dropped, so ``98765``, ``9876543210`` and ``+91 98765 43210``
    all find ``+919876543210``."""
    return (
        f"%{_escape_like(term)}%",
        f"%{_escape_like(_PHONE_NOISE_RE.sub('', term))}%",
    )


def _sp_not_found() -> AppException:
    return AppException(
        "Service provider not found.", status_code=status.HTTP_404_NOT_FOUND, code=SP_NOT_FOUND
    )


def _pro_not_found() -> AppException:
    return AppException(
        "Professional not found.", status_code=status.HTTP_404_NOT_FOUND, code=PRO_NOT_FOUND
    )


class AdminTeamService:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    @staticmethod
    def _provider_rows_stmt() -> Select:
        """Owners with their profile and active team size: the one statement
        behind search and the owner detail, so the two rows can't drift."""
        team_size = (
            select(
                Professional.service_provider_id.label("sp_id"),
                func.count().label("n"),
            )
            .where(
                Professional.is_active.is_(True),
                Professional.user_id != Professional.service_provider_id,
            )
            .group_by(Professional.service_provider_id)
            .subquery()
        )
        return (
            select(User, ProviderProfile, func.coalesce(team_size.c.n, 0))
            .join(ProviderProfile, ProviderProfile.user_id == User.id)
            .outerjoin(team_size, team_size.c.sp_id == User.id)
        )

    @staticmethod
    def _provider_row(user: User, profile: ProviderProfile, count: int) -> AdminProviderRow:
        return AdminProviderRow(
            user_id=user.id,
            name=user.name,
            phone=user.phone,
            business_name=profile.business_name,
            kyc_status=profile.kyc_status,
            is_online=profile.is_online,
            user_is_active=user.is_active,
            active_pro_count=count,
            created_at=user.created_at,
        )

    async def search_providers(
        self,
        q: str | None,
        page: int,
        per_page: int,
        *,
        is_active: bool | None = None,
        kyc_status: KYCStatus | None = None,
    ) -> list[AdminProviderRow]:
        """Owners, newest first, optionally matching ``q`` against phone, name
        or business name (see ``_search_patterns``), and (SVC-427) filtered by
        the owner's account ``is_active`` and the SP's ``kyc_status``. One
        statement per page, counts included.
        """
        stmt = self._provider_rows_stmt()
        if is_active is not None:
            stmt = stmt.where(User.is_active.is_(is_active))
        if kyc_status is not None:
            stmt = stmt.where(ProviderProfile.kyc_status == kyc_status)
        term = (q or "").strip()
        if term:
            text_pattern, phone_pattern = _search_patterns(term)
            stmt = stmt.where(
                or_(
                    User.phone.ilike(phone_pattern, escape="\\"),
                    User.name.ilike(text_pattern, escape="\\"),
                    ProviderProfile.business_name.ilike(text_pattern, escape="\\"),
                )
            )
        stmt = (
            stmt.order_by(User.created_at.desc(), User.id)
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
        return [self._provider_row(*row) for row in (await self.db.execute(stmt)).all()]

    async def provider(self, sp_user_id: uuid.UUID) -> AdminProviderDetail:
        """One owner: the row the search returns plus the SP page's aggregates
        (SVC-427) and their active service request ban (SVC-508). 404
        ``SP_NOT_FOUND``."""
        row = (
            await self.db.execute(self._provider_rows_stmt().where(User.id == sp_user_id))
        ).first()
        if row is None:
            raise _sp_not_found()
        _, profile, _ = row
        lat, lng = profile.service_area_lat, profile.service_area_lng
        services = (
            await self.db.execute(
                select(Service.id, Service.name, Service.is_active)
                .join(ProviderServiceLink, ProviderServiceLink.service_id == Service.id)
                .where(ProviderServiceLink.provider_id == sp_user_id)
                .order_by(Service.name, Service.id)
            )
        ).all()
        return AdminProviderDetail(
            **self._provider_row(*row).model_dump(),
            service_area=(
                AdminServiceArea(lat=lat, lng=lng, radius_km=profile.service_area_radius_km)
                if lat is not None and lng is not None
                else None
            ),
            avg_rating=profile.avg_rating or 0.0,
            total_completed_jobs=profile.total_completed_jobs or 0,
            services=[
                AdminProviderService(id=sid, name=name, is_active=bool(active))
                for sid, name, active in services
            ],
            bookings_30d=await self._booking_volume(sp_user_id),
            active_ban=await active_sp_ban(self.db, sp_user_id),
        )

    async def _booking_volume(self, sp_user_id: uuid.UUID) -> AdminBookingVolume:
        """Bookings CREATED for this SP in the last 30 IST days, today included:
        ``created_at`` on or after IST midnight of ``since``, which is the
        ``created_from`` rule of ``GET /admin/bookings``."""
        since = datetime.now(_IST).date() - timedelta(days=BOOKING_VOLUME_DAYS - 1)
        start = datetime.combine(since, time.min, tzinfo=_IST)
        counts = dict(
            (
                await self.db.execute(
                    select(Booking.status, func.count())
                    .where(Booking.provider_id == sp_user_id, Booking.created_at >= start)
                    .group_by(Booking.status)
                )
            ).all()
        )
        by_status = {s: counts.get(s, 0) for s in BookingStatus}
        return AdminBookingVolume(since=since, total=sum(by_status.values()), by_status=by_status)

    async def _require_owner(self, sp_user_id: uuid.UUID) -> ProviderProfile:
        # A plain read: unlike /providers/me, admin must never create an SP.
        profile = await self.db.scalar(
            select(ProviderProfile).where(ProviderProfile.user_id == sp_user_id)
        )
        if profile is None:
            raise _sp_not_found()
        return profile

    def _team_rows_stmt(self) -> Select:
        """Pro rows with their person's phone and active flag and their active
        job count: one statement, whatever the team size."""
        jobs = (
            select(Booking.professional_id.label("pro_id"), func.count().label("n"))
            .where(
                Booking.professional_id.is_not(None),
                Booking.status.in_(ACTIVE_JOB_STATUSES),
            )
            .group_by(Booking.professional_id)
            .subquery()
        )
        return (
            select(
                Professional,
                User.phone,
                User.is_active,
                func.coalesce(jobs.c.n, 0),
                # The owner's KYC, which a Pro-for-self shows (SVC-329).
                ProviderProfile.kyc_status,
            )
            .join(User, User.id == Professional.user_id)
            .outerjoin(jobs, jobs.c.pro_id == Professional.id)
            .outerjoin(ProviderProfile, ProviderProfile.user_id == Professional.service_provider_id)
        )

    @staticmethod
    def _team_pro(
        pro: Professional,
        phone: str,
        user_active: bool,
        jobs: int,
        sp_kyc_status: KYCStatus | None,
    ) -> AdminTeamPro:
        return AdminTeamPro(
            id=pro.id,
            service_provider_id=pro.service_provider_id,
            user_id=pro.user_id,
            display_name=pro.display_name,
            phone=phone,
            user_is_active=user_active,
            profile_photo_url=pro.profile_photo_url,
            kyc_status=effective_kyc_status(pro, sp_kyc_status),
            is_online=pro.is_online,
            is_active=pro.is_active,
            is_self=pro.is_self,
            accepts_direct_jobs=pro.accepts_direct_jobs,
            active_job_count=jobs,
            created_at=pro.created_at,
        )

    async def team(self, sp_user_id: uuid.UUID) -> list[AdminTeamPro]:
        """Every Pro row under this owner, removed ones included: Pro-for-self
        first, then active before removed, then by join date."""
        await self._require_owner(sp_user_id)
        stmt = (
            self._team_rows_stmt()
            .where(Professional.service_provider_id == sp_user_id)
            .order_by(
                Professional.user_id != sp_user_id,
                Professional.is_active.desc(),
                Professional.created_at,
                Professional.id,
            )
        )
        return [self._team_pro(*row) for row in (await self.db.execute(stmt)).all()]

    async def _team_pro_by_id(self, pro_id: uuid.UUID) -> AdminTeamPro | None:
        row = (
            await self.db.execute(self._team_rows_stmt().where(Professional.id == pro_id))
        ).first()
        return self._team_pro(*row) if row is not None else None

    async def invites(self, sp_user_id: uuid.UUID) -> list[ProviderTeamInvite]:
        """The owner's invite history, every status, via ``list_invites`` (which
        saves its stale PENDING -> EXPIRED flip; the router commits)."""
        await self._require_owner(sp_user_id)
        return await TeamService(self.db).list_invites(sp_user_id)

    # ------------------------------------------------------------------
    # Pro directory (SVC-427)
    # ------------------------------------------------------------------

    @staticmethod
    def _effective_kyc_expr():
        """``effective_kyc_status`` in SQL: a Pro-for-self shows (and so is
        filtered by) its SP's KYC, every other row its own."""
        return case(
            (
                Professional.user_id == Professional.service_provider_id,
                func.coalesce(ProviderProfile.kyc_status, Professional.kyc_status),
            ),
            else_=Professional.kyc_status,
        )

    def _pro_list_stmt(self) -> Select:
        """``_team_rows_stmt`` plus the owner's user row, for the directory row."""
        owner = aliased(User, name="owner")
        return (
            self._team_rows_stmt()
            .add_columns(owner, ProviderProfile.business_name)
            .join(owner, owner.id == Professional.service_provider_id)
        )

    def _pro_list_row(
        self,
        pro: Professional,
        phone: str,
        user_active: bool,
        jobs: int,
        sp_kyc_status: KYCStatus | None,
        owner: User,
        business_name: str | None,
    ) -> AdminProListRow:
        return AdminProListRow(
            **self._team_pro(pro, phone, user_active, jobs, sp_kyc_status).model_dump(),
            service_provider=AdminProOwner(
                user_id=owner.id,
                name=owner.name,
                phone=owner.phone,
                business_name=business_name,
            ),
        )

    async def search_pros(
        self,
        *,
        q: str | None,
        sp_user_id: uuid.UUID | None,
        is_active: bool | None,
        kyc_status: KYCStatus | None,
        is_online: bool | None,
        page: int,
        per_page: int,
    ) -> tuple[list[AdminProListRow], int]:
        """Every Pro row across all owners (removed ones too, unless
        ``is_active`` says otherwise), newest first, and the total matching.
        ``q`` matches the display name or the Pro's phone, as owner search
        does. ``kyc_status`` matches the KYC each row shows (a Pro-for-self's
        is its owner's), so a row never shows a status its filter leaves out."""
        filters = []
        if sp_user_id is not None:
            filters.append(Professional.service_provider_id == sp_user_id)
        if is_active is not None:
            filters.append(Professional.is_active.is_(is_active))
        if is_online is not None:
            filters.append(Professional.is_online.is_(is_online))
        if kyc_status is not None:
            filters.append(self._effective_kyc_expr() == kyc_status)
        term = (q or "").strip()
        if term:
            text_pattern, phone_pattern = _search_patterns(term)
            filters.append(
                or_(
                    User.phone.ilike(phone_pattern, escape="\\"),
                    Professional.display_name.ilike(text_pattern, escape="\\"),
                )
            )

        total = await self.db.scalar(
            select(func.count())
            .select_from(Professional)
            .join(User, User.id == Professional.user_id)
            .outerjoin(ProviderProfile, ProviderProfile.user_id == Professional.service_provider_id)
            .where(*filters)
        )
        stmt = (
            self._pro_list_stmt()
            .where(*filters)
            .order_by(Professional.created_at.desc(), Professional.id)
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
        rows = [self._pro_list_row(*row) for row in (await self.db.execute(stmt)).all()]
        return rows, total

    async def pro_detail(self, pro_id: uuid.UUID) -> AdminProDetail:
        """One Pro row, removed or not, its owner, and (SVC-427) its rating and
        completed jobs by the SVC-396 trust-card rules."""
        row = (
            await self.db.execute(self._pro_list_stmt().where(Professional.id == pro_id))
        ).first()
        if row is None:
            raise _pro_not_found()
        avg, rating_count = (
            await self.db.execute(
                select(func.avg(Review.rating), func.count(Review.id)).where(
                    Review.professional_id == pro_id
                )
            )
        ).one()
        completed = await self.db.scalar(
            select(func.count()).where(
                Booking.professional_id == pro_id,
                Booking.status == BookingStatus.COMPLETED,
            )
        )
        return AdminProDetail(
            **self._pro_list_row(*row).model_dump(),
            rating_avg=round(float(avg), 1) if avg is not None else None,
            rating_count=rating_count,
            completed_job_count=completed,
        )

    async def actions(
        self,
        *,
        target_type: str | None,
        target_id: uuid.UUID | None,
        sp_user_id: uuid.UUID | None,
        page: int,
        per_page: int,
    ) -> list[AdminActionRow]:
        """The 3 team actions, newest first: the owner history on the Teams
        screen, which support reads too, so it must never show more (SVC-423).
        ``sp_user_id`` matches an owner on either side of the action, so a
        reassign shows in both owners' histories.

        A Pro row's history (``target_type="professional"`` and ``target_id``
        both given) also includes the two actions stored under another target
        (SVC-427 follow-up): a reassign that landed the person on this row (new
        or reactivated; the target is the row they left, this row is
        ``details.to_professional_id``), and a deactivation that removed this
        row (target is the user; this row is in
        ``details.removed_professional_ids``). One ``WHERE`` with ``OR``, so a
        row matching two ways comes back once. Every other combination of
        filters is an exact match on the stored target, as before.
        """
        stmt = (
            select(AdminAction, User.name)
            .join(User, User.id == AdminAction.admin_user_id)
            .where(AdminAction.action.in_(TEAM_ACTIONS))
        )
        if target_type == "professional" and target_id is not None:
            pro_id = str(target_id)
            stmt = stmt.where(
                or_(
                    and_(
                        AdminAction.target_type == "professional",
                        AdminAction.target_id == pro_id,
                    ),
                    and_(
                        AdminAction.action == "pro_reassigned",
                        AdminAction.details["to_professional_id"].astext == pro_id,
                    ),
                    and_(
                        AdminAction.action == "user_deactivated",
                        AdminAction.details.contains({"removed_professional_ids": [pro_id]}),
                    ),
                )
            )
        else:
            if target_type is not None:
                stmt = stmt.where(AdminAction.target_type == target_type)
            if target_id is not None:
                stmt = stmt.where(AdminAction.target_id == str(target_id))
        if sp_user_id is not None:
            stmt = stmt.where(
                or_(AdminAction.sp_user_id == sp_user_id, AdminAction.to_sp_user_id == sp_user_id)
            )
        stmt = (
            stmt.order_by(AdminAction.created_at.desc(), AdminAction.id)
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
        return [
            AdminActionRow(
                id=row.id,
                admin_user_id=row.admin_user_id,
                admin_name=admin_name,
                action=row.action,
                target_type=row.target_type,
                target_id=row.target_id,
                sp_user_id=row.sp_user_id,
                to_sp_user_id=row.to_sp_user_id,
                reason=row.reason,
                details=row.details,
                created_at=row.created_at,
            )
            for row, admin_name in (await self.db.execute(stmt)).all()
        ]

    # ------------------------------------------------------------------
    # Mutations: each writes exactly one admin_actions row
    # ------------------------------------------------------------------

    async def deactivate_user(
        self, actor: AuditActor, user_id: uuid.UUID, reason: str | None
    ) -> bool:
        """``TeamService.deactivate_user`` plus its audit row. False for an
        unknown user (nothing written).

        ``sp_user_id`` is the person themself if they own an SP; otherwise the
        owner whose team they were removed from, if any. (One person has at
        most one active Pro row, and an owner's is their Pro-for-self.)
        """
        before = snapshot("user", await self.db.get(User, user_id))
        result = await TeamService(self.db).deactivate_user(user_id)
        if result is None:
            return False
        user, removed = result
        is_owner = (
            await self.db.scalar(
                select(ProviderProfile.id).where(ProviderProfile.user_id == user_id)
            )
            is not None
        )
        sp_user_id = (
            user_id if is_owner else (removed[0][0].service_provider_id if removed else None)
        )
        await audit_admin_action(
            self.db,
            actor,
            action="user_deactivated",
            target_type="user",
            target_id=user_id,
            reason=reason,
            sp_user_id=sp_user_id,
            before=before,
            after=snapshot("user", user),
            details={
                "removed_professional_ids": [str(pro.id) for pro, _ in removed],
                "self_reenabled_sp_ids": [
                    str(pro.service_provider_id) for pro, reenabled in removed if reenabled
                ],
            },
        )
        return True

    async def force_remove(self, actor: AuditActor, pro_id: uuid.UUID, reason: str) -> bool:
        """Soft-remove a Pro on the owner's behalf, through ``remove_pro``: so
        404 if missing or already removed, 400 for a Pro-for-self, 409 while on
        a job. Returns ``self_reenabled``."""
        pro = await self.db.get(Professional, pro_id)
        if pro is None:
            raise _pro_not_found()
        sp_id = pro.service_provider_id
        before = snapshot("professional", pro)
        self_reenabled = await TeamService(self.db).remove_pro(sp_id, pro_id)
        await audit_admin_action(
            self.db,
            actor,
            action="pro_force_removed",
            target_type="professional",
            target_id=pro_id,
            reason=reason,
            sp_user_id=sp_id,
            before=before,
            after=snapshot("professional", pro),
            details={
                "sp_user_id": str(sp_id),
                "user_id": str(pro.user_id),
                "self_reenabled": self_reenabled,
            },
        )
        logger.info(
            "admin.pro_force_removed pro_id=%s sp=%s admin=%s", pro_id, sp_id, actor.admin_id
        )
        return self_reenabled

    async def reassign(
        self,
        actor: AuditActor,
        pro_id: uuid.UUID,
        target_sp_user_id: uuid.UUID,
        reason: str,
    ) -> tuple[uuid.UUID, AdminTeamPro, bool, bool]:
        """Move a person from their owner's team to another owner's, by admin
        authority: no invite, no accept. Returns ``(old_professional_id, new
        row, reactivated, self_reenabled)``.

        KYC is never copied between owners (Option A): KYC lives on the row.
        If the target already has an old row for this person it is
        reactivated with its own KYC, as ``accept_invite`` does; otherwise a
        new row starts PENDING. Either way it starts offline.

        Lock order: the person's user row FOR UPDATE (``accept_invite``'s
        lock, so an accept can't add a second active row meanwhile), then the
        Pro row and the old owner's Pro-for-self inside ``remove_pro``. Two
        admins moving the same Pro serialize on the user row; the second finds
        the source row removed and gets a 404.
        """
        pro = await self.db.get(Professional, pro_id)
        if pro is None or not pro.is_active:
            raise _pro_not_found()
        if pro.is_self:
            raise AppException(
                "An owner's own professional profile can't be moved to another team.",
                status_code=status.HTTP_400_BAD_REQUEST,
                code=CANNOT_REASSIGN_SELF,
            )
        from_sp_id = pro.service_provider_id
        if target_sp_user_id == from_sp_id:
            raise AppException(
                "This professional is already on that team.",
                status_code=status.HTTP_400_BAD_REQUEST,
                code=SAME_SERVICE_PROVIDER,
            )

        target = (
            await self.db.execute(
                select(ProviderProfile, User.is_active)
                .join(User, User.id == ProviderProfile.user_id)
                .where(ProviderProfile.user_id == target_sp_user_id)
            )
        ).first()
        if target is None:
            raise AppException(
                "Target service provider not found.",
                status_code=status.HTTP_404_NOT_FOUND,
                code=TARGET_SP_NOT_FOUND,
            )
        target_profile, target_active = target
        if not target_active:
            raise AppException(
                "The target service provider's account is deactivated.",
                status_code=status.HTTP_409_CONFLICT,
                code=TARGET_SP_INACTIVE,
            )
        # The invite gate (SVC-327): the Pro's payouts settle to the new owner.
        if target_profile.kyc_status != KYCStatus.VERIFIED:
            raise AppException(
                "The target service provider hasn't completed KYC.",
                status_code=status.HTTP_409_CONFLICT,
                code=TARGET_SP_KYC_INCOMPLETE,
            )

        person = await self.db.scalar(
            select(User)
            .where(User.id == pro.user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not person.is_active:
            raise AppException(
                "This person's account is deactivated.",
                status_code=status.HTTP_409_CONFLICT,
                code=USER_INACTIVE,
            )
        rows = (
            (
                await self.db.execute(
                    select(Professional)
                    .where(Professional.user_id == person.id)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        source = next((r for r in rows if r.id == pro_id), None)
        if source is None or not source.is_active or source.service_provider_id != from_sp_id:
            # Moved or removed by someone else while we waited for the lock.
            raise _pro_not_found()
        existing = next((r for r in rows if r.service_provider_id == target_sp_user_id), None)
        if existing is not None and existing.is_active:
            raise AppException(
                "This person is already on the target team.",
                status_code=status.HTTP_409_CONFLICT,
                code=ALREADY_ON_TEAM,
            )

        before = snapshot("professional", source)
        self_reenabled = await TeamService(self.db).remove_pro(from_sp_id, pro_id)

        reactivated = existing is not None
        if existing is not None:
            existing.is_active = True
            existing.is_online = False
            new_row = existing
        else:
            new_row = Professional(
                service_provider_id=target_sp_user_id,
                user_id=person.id,
                display_name=professional_display_name(person.name),
                is_online=False,
            )
            self.db.add(new_row)
        await self.db.flush()

        await audit_admin_action(
            self.db,
            actor,
            action="pro_reassigned",
            target_type="professional",
            target_id=pro_id,
            reason=reason,
            sp_user_id=from_sp_id,
            to_sp_user_id=target_sp_user_id,
            # The row they left, then the row they're on now.
            before=before,
            after=snapshot("professional", new_row),
            details={
                "user_id": str(person.id),
                "from_sp_user_id": str(from_sp_id),
                "to_sp_user_id": str(target_sp_user_id),
                "to_professional_id": str(new_row.id),
                "reactivated": reactivated,
                "kyc_status": new_row.kyc_status.value,
                "self_reenabled": self_reenabled,
            },
        )
        logger.info(
            "admin.pro_reassigned pro_id=%s from=%s to=%s new_pro_id=%s admin=%s",
            pro_id,
            from_sp_id,
            target_sp_user_id,
            new_row.id,
            actor.admin_id,
        )
        return pro_id, await self._team_pro_by_id(new_row.id), reactivated, self_reenabled
