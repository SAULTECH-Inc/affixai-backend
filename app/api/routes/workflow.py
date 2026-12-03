"""Workflow routes — owner-side actions + guest token endpoints.

Mounted at:
  /api/v1/documents/{id}/...        — owner-side workflow controls (JWT auth)
  /api/v1/shared/{invite_token}/... — guest-side actions (token = credential)
"""
from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from loguru import logger

from app.common.deps import get_current_user
from app.core.encryption import decrypt, encrypt
from app.common.services.audit_service import log_audit
from app.common.services.email_service import send_collaboration_invite_email
from app.common.services.webhook_dispatcher import (
    WebhookEventType,
    dispatch_event,
)
from app.common.services.workflow import (
    participants_to_notify,
    record_decline,
    record_signature,
    send_for_signature,
    snapshot,
    void,
    mark_viewed,
    is_participant_actionable,
)
from app.common.services.local_storage import save_bytes as storage_save, fetch_file_bytes, serve_file
from app.db.models.document_comment import DocumentComment
from app.core.config import settings
from app.db.models.audit_log import AuditAction
from app.db.models.document import Document, RoutingMode, RoutingStatus
from app.db.models.document_participant import (
    DocumentParticipant,
    ParticipantRole,
    ParticipantStatus,
)
from app.db.models.document_signing_target import (
    DocumentSigningTarget,
    SigningTargetKind,
)
from app.db.models.user import User
from app.common.services.manual_stamp import Placement, restamp_pdf
from app.models.auth_schemas import MessageOut
from app.models.document_schemas import AssetOut, PlacementDto
from app.models.workflow_schemas import (
    DeclineDto,
    GuestCommentCreateDto,
    GuestCommentOut,
    GuestDocumentOut,
    GuestParticipantOut,
    ParticipantSigningDraftIn,
    ParticipantSigningDraftOut,
    RejectDto,
    SendForSignatureDto,
    SigningTargetIn,
    SigningTargetOut,
    VoidWorkflowDto,
    WorkflowStatusOut,
)


owner_router = APIRouter()   # mounted at /api/v1/documents
guest_router = APIRouter()   # mounted at /api/v1/shared

_SIGNING_DRAFT_KEY = "participant_signing_draft_encrypted"
_SIGNING_DRAFT_SAVED_AT_KEY = "participant_signing_draft_saved_at"


# ---- Helpers ----------------------------------------------------------------


async def _get_owned_doc(document_id: UUID, user: User) -> Document:
    doc = await Document.get_or_none(id=document_id, deleted_at=None)
    if not doc or doc.user_id != user.id:
        raise HTTPException(404, "Document not found")
    return doc


async def _get_participant_by_token(token: str) -> tuple[Document, DocumentParticipant]:
    """Resolve a magic-link token to its (document, participant) pair.

    Raises 404 for invalid / expired (deleted_at) tokens — we intentionally
    don't distinguish "wrong token" vs "doesn't exist" to avoid leaking
    information.
    """
    p = await DocumentParticipant.get_or_none(invite_token=token, deleted_at=None)
    if not p:
        raise HTTPException(404, "Invitation not found or revoked")
    if p.status == ParticipantStatus.REVOKED:
        raise HTTPException(403, "This invitation has been revoked")
    doc = await Document.get_or_none(id=p.document_id, deleted_at=None)
    if not doc:
        raise HTTPException(404, "Document no longer exists")
    return doc, p


def _build_status_out(doc: Document, snap) -> WorkflowStatusOut:
    return WorkflowStatusOut(
        routing_status=doc.routing_status,
        routing_mode=doc.routing_mode,
        sent_at=doc.sent_at,
        expires_at=doc.expires_at,
        completed_at=doc.completed_at,
        declined_reason=doc.declined_reason,
        total_required=snap.total_required,
        completed_required=snap.completed_required,
        is_complete=snap.is_complete,
        is_expired=snap.is_expired,
        next_actor_email=snap.next_actor.email if snap.next_actor else None,
        next_actor_id=snap.next_actor.id if snap.next_actor else None,
    )


def _invite_url(token: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/invite/{token}"


# =============================================================================
# Owner-side endpoints
# =============================================================================


@owner_router.get("/{document_id}/workflow", response_model=WorkflowStatusOut)
async def get_workflow_status(
    document_id: UUID, user: User = Depends(get_current_user)
) -> WorkflowStatusOut:
    doc = await _get_owned_doc(document_id, user)
    snap = await snapshot(doc)
    return _build_status_out(doc, snap)


@owner_router.post("/{document_id}/send", response_model=WorkflowStatusOut)
async def send_document_for_signature(
    document_id: UUID,
    payload: SendForSignatureDto,
    user: User = Depends(get_current_user),
) -> WorkflowStatusOut:
    """Transition the document to SENT and dispatch invitation emails.

    Routing mode + optional expiry are set here (overrides any prior values).
    For SEQUENTIAL flows, only the first signer is notified now; the rest
    receive emails as each predecessor signs.
    """
    doc = await _get_owned_doc(document_id, user)
    doc.routing_mode = payload.routing_mode
    if payload.expires_at:
        doc.expires_at = payload.expires_at
    await doc.save()

    try:
        snap = await send_for_signature(
            doc, sender_user_id=user.id, expires_at=payload.expires_at
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    # Dispatch invitation emails. Best-effort — SMTP outages shouldn't reverse
    # the workflow transition we just made.
    sender_name = (
        " ".join(filter(None, [user.first_name, user.last_name])).strip()
        or user.email
    )
    to_notify = await participants_to_notify(doc)
    for p in to_notify:
        try:
            await send_collaboration_invite_email(
                email=p.email,
                document_name=doc.original_file_name or "document",
                sender_name=sender_name,
                role=p.role.value,
                invite_url=_invite_url(p.invite_token),
                personal_message=p.message or payload.message,
            )
        except Exception as exc:
            logger.warning(f"send-for-sig email failed for {p.email}: {exc}")

    await dispatch_event(
        WebhookEventType.DOCUMENT_SHARED,
        {
            "document_id": str(doc.id),
            "name": doc.original_file_name,
            "routing_mode": payload.routing_mode.value,
            "expires_at": (
                payload.expires_at.isoformat() if payload.expires_at else None
            ),
            "notified": [
                {"participant_id": str(p.id), "email": p.email, "role": p.role.value}
                for p in to_notify
            ],
        },
        user_id=user.id,
    )

    await log_audit(
        user_id=user.id,
        action=AuditAction.DOCUMENT_SHARED,
        entity_type="document",
        entity_id=str(doc.id),
        description=(
            f"Sent for signature ({payload.routing_mode.value}) "
            f"to {len(to_notify)} participant(s)"
        ),
        metadata={
            "mode": payload.routing_mode.value,
            "notified": [str(p.id) for p in to_notify],
            "expires_at": payload.expires_at.isoformat() if payload.expires_at else None,
        },
    )
    return _build_status_out(doc, snap)


@owner_router.post("/{document_id}/void", response_model=WorkflowStatusOut)
async def void_workflow(
    document_id: UUID,
    payload: VoidWorkflowDto,
    user: User = Depends(get_current_user),
) -> WorkflowStatusOut:
    doc = await _get_owned_doc(document_id, user)
    snap = await void(doc, reason=payload.reason)
    await log_audit(
        user_id=user.id,
        action=AuditAction.DOCUMENT_SHARED,
        entity_type="document",
        entity_id=str(doc.id),
        description="Voided workflow"
        + (f" ({payload.reason})" if payload.reason else ""),
    )
    return _build_status_out(doc, snap)


@owner_router.post("/{document_id}/remind", response_model=MessageOut)
async def remind_pending(
    document_id: UUID, user: User = Depends(get_current_user)
) -> MessageOut:
    """Re-send the invitation email to every participant whose action is
    still pending. For sequential workflows, only the current head-of-queue
    is notified (re-emailing later signers prematurely would be wrong)."""
    doc = await _get_owned_doc(document_id, user)
    if doc.routing_status not in {RoutingStatus.SENT, RoutingStatus.IN_PROGRESS}:
        raise HTTPException(
            400,
            f"Cannot remind on a workflow in state {doc.routing_status.value}",
        )
    sender_name = (
        " ".join(filter(None, [user.first_name, user.last_name])).strip()
        or user.email
    )
    sent_count = 0
    for p in await participants_to_notify(doc):
        try:
            await send_collaboration_invite_email(
                email=p.email,
                document_name=doc.original_file_name or "document",
                sender_name=sender_name,
                role=p.role.value,
                invite_url=_invite_url(p.invite_token),
                personal_message=p.message,
            )
            sent_count += 1
        except Exception as exc:
            logger.warning(f"reminder email failed for {p.email}: {exc}")
    return MessageOut(message=f"Reminded {sent_count} pending participant(s)")


# ---- Signing targets (owner side) ------------------------------------------


def _target_to_out(t: DocumentSigningTarget) -> SigningTargetOut:
    return SigningTargetOut(
        id=t.id,
        document_id=t.document_id,
        participant_id=t.participant_id,
        kind=t.kind,
        page=t.page,
        x=t.x,
        y=t.y,
        width=t.width,
        height=t.height,
        label=t.label,
        sort_order=t.sort_order,
        filled_at=t.filled_at,
        filled_value=t.filled_value,
        created_at=t.created_at,
    )


@owner_router.get(
    "/{document_id}/signing-targets",
    response_model=list[SigningTargetOut],
)
async def list_signing_targets(
    document_id: UUID, user: User = Depends(get_current_user)
) -> list[SigningTargetOut]:
    """List ALL signing targets on the document — used by the editor overlay
    to show every reserved spot the owner has dropped, regardless of which
    participant they belong to."""
    await _get_owned_doc(document_id, user)
    rows = await DocumentSigningTarget.filter(
        document_id=document_id, deleted_at=None
    ).order_by("page", "sort_order", "y")
    return [_target_to_out(t) for t in rows]


@owner_router.post(
    "/{document_id}/signing-targets",
    response_model=list[SigningTargetOut],
)
async def replace_signing_targets(
    document_id: UUID,
    payload: list[SigningTargetIn],
    user: User = Depends(get_current_user),
) -> list[SigningTargetOut]:
    """Replace the document's full set of signing targets.

    Editor convention: when the owner edits the layout we want to send the
    complete state, not deltas. Cleaner than tracking per-target dirty flags.
    """
    doc = await _get_owned_doc(document_id, user)
    # Validate every participant in the payload belongs to this document.
    pids = {p.participant_id for p in payload}
    if pids:
        valid = {
            p.id
            for p in await DocumentParticipant.filter(
                document_id=doc.id, deleted_at=None
            )
        }
        bad = pids - valid
        if bad:
            raise HTTPException(
                400,
                f"Targets reference participants not on this document: {bad}",
            )

    now = datetime.now(timezone.utc)
    # Soft-delete existing (UNFILLED) targets — keep filled-in ones around as
    # an audit trail of what got stamped.
    await DocumentSigningTarget.filter(
        document_id=doc.id, deleted_at=None, filled_at=None
    ).update(deleted_at=now)
    # Insert the new set.
    created: list[DocumentSigningTarget] = []
    for i, t in enumerate(payload):
        row = await DocumentSigningTarget.create(
            document_id=doc.id,
            participant_id=t.participant_id,
            kind=t.kind,
            page=t.page,
            x=t.x,
            y=t.y,
            width=t.width,
            height=t.height,
            label=t.label,
            sort_order=t.sort_order if t.sort_order is not None else i,
        )
        created.append(row)
    await log_audit(
        user_id=user.id,
        action=AuditAction.DOCUMENT_SHARED,
        entity_type="document",
        entity_id=str(doc.id),
        description=f"Updated signing targets ({len(created)} total)",
    )
    return [_target_to_out(t) for t in created]


@owner_router.delete(
    "/{document_id}/signing-targets/{target_id}",
    response_model=MessageOut,
)
async def delete_signing_target(
    document_id: UUID,
    target_id: UUID,
    user: User = Depends(get_current_user),
) -> MessageOut:
    await _get_owned_doc(document_id, user)
    t = await DocumentSigningTarget.get_or_none(
        id=target_id, document_id=document_id, deleted_at=None
    )
    if not t:
        raise HTTPException(404, "Signing target not found")
    t.deleted_at = datetime.now(timezone.utc)
    await t.save()
    return MessageOut(message="Signing target removed")


# =============================================================================
# Participant-side endpoint (JWT auth — registered user acting as participant)
# =============================================================================


async def _get_user_participant(
    document_id: UUID, user: User
) -> tuple[Document, DocumentParticipant]:
    doc = await Document.get_or_none(id=document_id, deleted_at=None)
    if not doc:
        raise HTTPException(404, "Document not found")

    participant = await DocumentParticipant.get_or_none(
        document_id=document_id,
        user_id=user.id,
        deleted_at=None,
    )
    if not participant:
        participant = await DocumentParticipant.get_or_none(
            document_id=document_id,
            email__iexact=user.email,
            deleted_at=None,
        )
    if not participant:
        raise HTTPException(403, "You are not a participant on this document")
    return doc, participant


def _participant_action_error(doc: Document, participant: DocumentParticipant) -> str:
    if doc.routing_status not in {
        RoutingStatus.DRAFT,
        RoutingStatus.SENT,
        RoutingStatus.IN_PROGRESS,
    }:
        status_label = doc.routing_status.value.replace("_", " ")
        return (
            f"This signing request is {status_label} and can no longer accept signatures."
        )
    if participant.role not in {ParticipantRole.SIGNER, ParticipantRole.REVIEWER}:
        return "This invitation is view-only. Contact the sender if you need to sign."
    if participant.status in {
        ParticipantStatus.SIGNED,
        ParticipantStatus.APPROVED,
        ParticipantStatus.DECLINED,
        ParticipantStatus.REVOKED,
    }:
        return "You have already completed your part of this signing request."
    if doc.routing_mode == RoutingMode.SEQUENTIAL:
        return "Another signer needs to complete their step before you can sign."
    return "This signing request is not available for your account. Refresh the page or contact the sender."


@owner_router.get(
    "/{document_id}/participant-draft",
    response_model=ParticipantSigningDraftOut,
)
async def get_participant_signing_draft(
    document_id: UUID,
    user: User = Depends(get_current_user),
) -> ParticipantSigningDraftOut:
    """Return the current participant's encrypted-at-rest editor draft."""
    _, participant = await _get_user_participant(document_id, user)
    metadata = participant.metadata or {}
    encrypted_draft = metadata.get(_SIGNING_DRAFT_KEY)
    if not encrypted_draft:
        return ParticipantSigningDraftOut()

    try:
        raw = json.loads(decrypt(encrypted_draft))
        placements = [PlacementDto(**item) for item in raw]
        saved_at = metadata.get(_SIGNING_DRAFT_SAVED_AT_KEY)
        return ParticipantSigningDraftOut(placements=placements, saved_at=saved_at)
    except Exception as exc:
        logger.exception(f"participant signing draft could not be decrypted: {exc}")
        # Keep the signer unblocked if an old/corrupt draft cannot be opened.
        metadata.pop(_SIGNING_DRAFT_KEY, None)
        metadata.pop(_SIGNING_DRAFT_SAVED_AT_KEY, None)
        participant.metadata = metadata
        await participant.save()
        return ParticipantSigningDraftOut()


@owner_router.put(
    "/{document_id}/participant-draft",
    response_model=ParticipantSigningDraftOut,
)
async def save_participant_signing_draft(
    document_id: UUID,
    payload: ParticipantSigningDraftIn,
    user: User = Depends(get_current_user),
) -> ParticipantSigningDraftOut:
    """Save a participant's signing placements without signing the document."""
    doc, participant = await _get_user_participant(document_id, user)
    if doc.routing_status not in {
        RoutingStatus.DRAFT,
        RoutingStatus.SENT,
        RoutingStatus.IN_PROGRESS,
    }:
        raise HTTPException(409, "This signing request is no longer active.")
    if participant.role not in {ParticipantRole.SIGNER, ParticipantRole.REVIEWER}:
        raise HTTPException(403, "This invitation is view-only.")
    if participant.status in {
        ParticipantStatus.SIGNED,
        ParticipantStatus.APPROVED,
        ParticipantStatus.DECLINED,
        ParticipantStatus.REVOKED,
    }:
        raise HTTPException(409, "Your part of this signing request is already complete.")

    saved_at = datetime.now(timezone.utc)
    metadata = dict(participant.metadata or {})
    if payload.placements:
        raw_placements = [
            placement.model_dump(mode="json") for placement in payload.placements
        ]
        serialized = json.dumps(raw_placements, separators=(",", ":"))
        if len(serialized.encode("utf-8")) > 1_000_000:
            raise HTTPException(413, "Signing draft is too large to save.")
        metadata[_SIGNING_DRAFT_KEY] = encrypt(serialized)
        metadata[_SIGNING_DRAFT_SAVED_AT_KEY] = saved_at.isoformat()
    else:
        metadata.pop(_SIGNING_DRAFT_KEY, None)
        metadata.pop(_SIGNING_DRAFT_SAVED_AT_KEY, None)
    participant.metadata = metadata
    await participant.save()

    return ParticipantSigningDraftOut(
        placements=payload.placements,
        saved_at=saved_at if payload.placements else None,
    )


_PARTICIPANT_ASSET_MAX_BYTES = 10 * 1024 * 1024
_PARTICIPANT_ASSET_MAX_PER_DOCUMENT = 50
_PARTICIPANT_IMAGE_TYPES = (
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"GIF87a", "image/gif", "gif"),
    (b"GIF89a", "image/gif", "gif"),
    (b"BM", "image/bmp", "bmp"),
)


def _participant_document_assets(doc: Document) -> dict[str, dict]:
    metadata = doc.metadata if isinstance(doc.metadata, dict) else {}
    assets = metadata.get("assets") or {}
    return assets if isinstance(assets, dict) else {}


def _ensure_participant_can_upload_asset(
    doc: Document, participant: DocumentParticipant
) -> None:
    if doc.routing_status not in {
        RoutingStatus.DRAFT,
        RoutingStatus.SENT,
        RoutingStatus.IN_PROGRESS,
    }:
        raise HTTPException(409, "This signing request is no longer active.")
    if participant.role not in {ParticipantRole.SIGNER, ParticipantRole.REVIEWER}:
        raise HTTPException(403, "This invitation is view-only.")
    if participant.status in {
        ParticipantStatus.SIGNED,
        ParticipantStatus.APPROVED,
        ParticipantStatus.DECLINED,
        ParticipantStatus.REVOKED,
    }:
        raise HTTPException(409, "Your part of this signing request is already complete.")


@owner_router.post(
    "/{document_id}/participant-assets", response_model=AssetOut
)
async def upload_participant_document_asset(
    document_id: UUID,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
) -> AssetOut:
    """Let an active signer attach an image to their saved signing draft."""
    doc, participant = await _get_user_participant(document_id, user)
    _ensure_participant_can_upload_asset(doc, participant)

    content = await file.read()
    if not content:
        raise HTTPException(400, "Empty file")
    if len(content) > _PARTICIPANT_ASSET_MAX_BYTES:
        raise HTTPException(413, "Images must be 10MB or smaller.")

    image_type = next(
        (entry for entry in _PARTICIPANT_IMAGE_TYPES if content.startswith(entry[0])),
        None,
    )
    if not image_type:
        raise HTTPException(400, "Unsupported image. Use PNG, JPEG, GIF or BMP.")
    _, mime_type, extension = image_type

    width = height = None
    try:
        from PIL import Image as PILImage

        with PILImage.open(io.BytesIO(content)) as image:
            width, height = image.size
            image.verify()
    except Exception as exc:
        raise HTTPException(400, "That image could not be read.") from exc

    existing = _participant_document_assets(doc)
    if len(existing) >= _PARTICIPANT_ASSET_MAX_PER_DOCUMENT:
        raise HTTPException(400, "This document already has 50 images.")

    stored = storage_save(content, f"asset.{extension}", folder="assets")
    asset_id = uuid4().hex
    metadata = dict(doc.metadata) if isinstance(doc.metadata, dict) else {}
    assets = dict(metadata.get("assets") or {})
    assets[asset_id] = {
        "url": stored["url"],
        "mime_type": mime_type,
        "size": len(content),
        "width": width,
        "height": height,
    }
    doc.metadata = {**metadata, "assets": assets}
    await doc.save()

    return AssetOut(
        asset_id=asset_id,
        mime_type=mime_type,
        size=len(content),
        width=width,
        height=height,
    )


@owner_router.get("/{document_id}/participant-assets/{asset_id}")
async def get_participant_document_asset(
    document_id: UUID,
    asset_id: str,
    user: User = Depends(get_current_user),
) -> Response:
    """Serve an attached image only to an authenticated document participant."""
    _, participant = await _get_user_participant(document_id, user)
    if participant.status == ParticipantStatus.REVOKED:
        raise HTTPException(403, "This invitation has been revoked.")

    doc = await Document.get_or_none(id=document_id, deleted_at=None)
    entry = _participant_document_assets(doc).get(asset_id) if doc else None
    if not isinstance(entry, dict) or not entry.get("url"):
        raise HTTPException(404, "Asset not found")

    try:
        data = await fetch_file_bytes(entry["url"])
    except Exception as exc:
        logger.warning(f"participant asset {asset_id} read failed: {exc}")
        raise HTTPException(404, "Asset file is unavailable") from exc

    return Response(
        content=data,
        media_type=entry.get("mime_type") or "application/octet-stream",
        headers={"Cache-Control": "private, max-age=300"},
    )


@owner_router.post("/{document_id}/participant-sign", response_model=WorkflowStatusOut)
async def participant_sign(
    document_id: UUID,
    placements: str = Form(default="[]"),   # JSON-encoded PlacementDto list
    user: User = Depends(get_current_user),
) -> WorkflowStatusOut:
    """Allow a registered user who is an active participant to sign the document.

    Accepts a JSON-encoded list of placements (same schema as the owner
    restamp endpoint). The user's saved signature is applied where requested.
    The stamped PDF is saved as ``completed_file_url`` and the workflow advances
    as it would for a guest signing via a magic link.
    """
    # -- Resolve document -------------------------------------------------------
    doc, p = await _get_user_participant(document_id, user)

    # -- Verify it is their turn ------------------------------------------------
    if not await is_participant_actionable(doc, p):
        raise HTTPException(409, _participant_action_error(doc, p))

    # -- Block on unresolved comments ------------------------------------------
    unresolved = await DocumentComment.filter(
        document_id=doc.id,
        participant_id=p.id,
        resolved=False,
        deleted_at=None,
    ).count()
    if unresolved:
        raise HTTPException(
            400,
            f"You have {unresolved} unresolved comment(s). "
            "Remove or resolve them before signing.",
        )

    # -- Parse and validate placement list -------------------------------------
    try:
        raw_placements = json.loads(placements)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, f"Invalid placements JSON: {exc}") from exc
    try:
        placement_dtos: list[PlacementDto] = [PlacementDto(**item) for item in raw_placements]
    except Exception as exc:
        raise HTTPException(400, f"Invalid placement data: {exc}") from exc

    # -- Fetch PDF bytes -------------------------------------------------------
    target = doc.completed_file_url or doc.file_url
    if not target:
        raise HTTPException(404, "Document file is no longer available")
    pdf_bytes = await fetch_file_bytes(target)

    # -- Stamp placements if provided ------------------------------------------
    if placement_dtos:
        placement_objs = [
            Placement(
                kind=pl.kind,           # type: ignore[arg-type]
                page=pl.page,
                x=pl.x,
                y=pl.y,
                value=pl.value,
                field_name=pl.field_name,
                fontsize=pl.fontsize,
                width=pl.width,
                height=pl.height,
                font_family=pl.font_family,
                bold=pl.bold,
                italic=pl.italic,
                color=pl.color,
                asset_id=pl.asset_id,
                url=pl.url,
                html=pl.html,
                rows=pl.rows,
                header=pl.header,
                col_widths=pl.col_widths,
                border_color=pl.border_color,
                fill_color=pl.fill_color,
                stroke_width=pl.stroke_width,
                shape_type=pl.shape_type,
                align=pl.align,
                keep_proportion=pl.keep_proportion,
            )
            for pl in placement_dtos
        ]

        stored_assets = _participant_document_assets(doc)
        assets = {
            asset_id: entry["url"]
            for asset_id, entry in stored_assets.items()
            if isinstance(entry, dict) and entry.get("url")
        }
        stamped_bytes, outcome = await restamp_pdf(
            pdf_bytes, placement_objs, user.id, assets=assets
        )
        if outcome.failed:
            raise HTTPException(
                400,
                "Some signing fields could not be added: " + "; ".join(outcome.errors),
            )
    else:
        stamped_bytes = pdf_bytes

    # -- Persist stamped PDF ---------------------------------------------------
    stored = storage_save(
        stamped_bytes,
        f"signed-{doc.id}-{uuid4().hex[:10]}.pdf",
        folder="signed",
    )
    doc.completed_file_url = stored["url"]
    doc.file_size = len(stamped_bytes)
    await doc.save()

    # -- Advance the workflow --------------------------------------------------
    try:
        snap = await record_signature(doc, p)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc

    # A completed signature consumes this participant's draft.
    metadata = dict(p.metadata or {})
    metadata.pop(_SIGNING_DRAFT_KEY, None)
    metadata.pop(_SIGNING_DRAFT_SAVED_AT_KEY, None)
    p.metadata = metadata
    await p.save()

    # -- Notify the next signer in sequential workflows ------------------------
    if doc.routing_mode == RoutingMode.SEQUENTIAL and not snap.is_complete:
        owner = (
            await User.get_or_none(id=doc.user_id, deleted_at=None)
            if doc.user_id else None
        )
        sender_name = (
            (" ".join(filter(None, [owner.first_name, owner.last_name])).strip()
             or owner.email)
            if owner else "Someone"
        )
        for next_p in await participants_to_notify(doc):
            try:
                await send_collaboration_invite_email(
                    email=next_p.email,
                    document_name=doc.original_file_name or "document",
                    sender_name=sender_name,
                    role=next_p.role.value,
                    invite_url=_invite_url(next_p.invite_token),
                    personal_message=next_p.message,
                )
            except Exception as exc:
                logger.warning(
                    f"sequential rollover email failed for {next_p.email}: {exc}"
                )

    await log_audit(
        user_id=user.id,
        action=AuditAction.DOCUMENT_SIGNED,
        entity_type="document",
        entity_id=str(doc.id),
        description=f"Signed by participant {p.email} (registered user)",
        metadata={"participant_id": str(p.id)},
    )

    return _build_status_out(doc, snap)


# =============================================================================
# Guest-side endpoints (no JWT — invite_token is the credential)
# =============================================================================


async def _guest_document_out(
    doc: Document,
    p: DocumentParticipant,
    *,
    is_my_turn: bool,
    sender_name: str | None,
) -> GuestDocumentOut:
    """Build the guest view of the document, including the targets THIS
    participant needs to fill. We never leak other participants' targets."""
    my_targets = await DocumentSigningTarget.filter(
        document_id=doc.id, participant_id=p.id, deleted_at=None
    ).order_by("page", "sort_order", "y")
    return GuestDocumentOut(
        document_id=doc.id,
        original_file_name=doc.original_file_name,
        file_mime_type=doc.file_mime_type,
        file_size=doc.file_size,
        routing_status=doc.routing_status,
        routing_mode=doc.routing_mode,
        sent_at=doc.sent_at,
        expires_at=doc.expires_at,
        completed_at=doc.completed_at,
        sender_name=sender_name,
        me=GuestParticipantOut(
            id=p.id,
            email=p.email,
            name=p.name,
            role=p.role,
            status=p.status,
            sequence_order=p.sequence_order,
            message=p.message,
            is_my_turn=is_my_turn,
        ),
        my_targets=[_target_to_out(t) for t in my_targets],
    )


@guest_router.get("/{invite_token}", response_model=GuestDocumentOut)
async def guest_view(invite_token: str):
    """Resolve a magic link to the document + participant view.

    Returns enough information for the guest landing page to render. We mark
    the participant as VIEWED on first access via this endpoint.
    """
    doc, p = await _get_participant_by_token(invite_token)
    is_my_turn = await is_participant_actionable(doc, p)
    # First-view tracking — only fires when the row hasn't been seen yet.
    if p.first_viewed_at is None:
        await mark_viewed(doc, p)

    # Resolve the sender's display name (the document owner).
    owner = await User.get_or_none(id=doc.user_id, deleted_at=None) if doc.user_id else None
    sender_name = None
    if owner:
        sender_name = (
            " ".join(filter(None, [owner.first_name, owner.last_name])).strip()
            or owner.email
        )
    return await _guest_document_out(
        doc, p, is_my_turn=is_my_turn, sender_name=sender_name
    )


@guest_router.get("/{invite_token}/file")
async def guest_download_file(invite_token: str):
    """Stream the PDF (latest stamped version, falling back to the original)
    for a guest holding a valid invite token."""
    doc, p = await _get_participant_by_token(invite_token)
    # Mark viewed if not already (covers cases where the file is fetched
    # before /shared/{token} is hit — e.g. an inline preview).
    if p.first_viewed_at is None:
        await mark_viewed(doc, p)

    target = doc.completed_file_url or doc.file_url
    if not target:
        raise HTTPException(404, "No file available")
    return serve_file(
        target,
        media_type=doc.file_mime_type or "application/pdf",
        filename=doc.original_file_name or "document.pdf",
    )


@guest_router.post("/{invite_token}/sign", response_model=WorkflowStatusOut)
async def guest_sign(
    invite_token: str,
    signature_image: UploadFile = File(...),
):
    """Apply the guest's signature to the document and advance the workflow.

    For the MVP guest signing experience, we accept the signature as a PNG
    image upload, stamp it bottom-right of the last page, save the new file,
    and record the participant as SIGNED. A richer placement editor for
    guests (drag-and-drop on the canvas) lives behind a future iteration —
    the current version gets out the door and progresses the workflow.
    """
    doc, p = await _get_participant_by_token(invite_token)
    if not await is_participant_actionable(doc, p):
        raise HTTPException(409, _participant_action_error(doc, p))

    # Block signing if this participant still has unresolved comments they
    # authored — they must remove them before submitting.
    unresolved = await DocumentComment.filter(
        document_id=doc.id,
        participant_id=p.id,
        resolved=False,
        deleted_at=None,
    ).count()
    if unresolved:
        raise HTTPException(
            400,
            f"You have {unresolved} unresolved comment(s). "
            "Remove or resolve them before signing.",
        )

    raw = await signature_image.read()
    if not raw:
        raise HTTPException(400, "Signature image is empty")
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "Signature image too large (max 5MB)")

    # Stamp the signature onto the latest version of the file and save it.
    target = doc.completed_file_url or doc.file_url
    if not target:
        raise HTTPException(404, "Document file is no longer available")
    pdf_bytes = await fetch_file_bytes(target)

    # If the owner placed targets for THIS participant, use them. Otherwise
    # try auto-deriving targets from anchored comments left on the document
    # (comments where page/x/y are set). This lets owners "mark" signature
    # spots by dropping a comment pin in the editor — guests then get those
    # positions auto-affixed on signing. Fall back to bottom-right if neither.
    my_targets = await DocumentSigningTarget.filter(
        document_id=doc.id,
        participant_id=p.id,
        deleted_at=None,
        filled_at=None,
    ).order_by("page", "sort_order", "y")

    if not my_targets:
        # Auto-derive from anchored comments. Prefer comments that belong to
        # the owner (participant_id is None = posted by an authenticated user).
        anchored = await DocumentComment.filter(
            document_id=doc.id,
            deleted_at=None,
        ).exclude(page=None).exclude(x=None).exclude(y=None).order_by("page", "y")

        if anchored:
            # Infer target kind from field_key when available; default to SIGNATURE.
            def _infer_kind(field_key: str | None) -> SigningTargetKind:
                if not field_key:
                    return SigningTargetKind.SIGNATURE
                fk = field_key.lower()
                if "initial" in fk:
                    return SigningTargetKind.INITIALS
                if "date" in fk or "time" in fk:
                    return SigningTargetKind.DATE
                if "text" in fk or "name" in fk or "title" in fk:
                    return SigningTargetKind.TEXT
                return SigningTargetKind.SIGNATURE

            created_targets: list[DocumentSigningTarget] = []
            for i, c in enumerate(anchored):
                t = await DocumentSigningTarget.create(
                    document_id=doc.id,
                    participant_id=p.id,
                    kind=_infer_kind(c.field_key),
                    page=c.page,
                    x=c.x,
                    y=c.y,
                    width=180.0,
                    height=36.0,
                    label=c.body[:80] if c.body else None,
                    sort_order=i,
                )
                created_targets.append(t)
            my_targets = created_targets

    if my_targets:
        stamped_bytes = _stamp_at_targets(pdf_bytes, raw, my_targets, participant=p)
        fill_time = datetime.now(timezone.utc)
        for t in my_targets:
            t.filled_at = fill_time
            # filled_value: signature → "signed"; date → ISO date; initials
            # → first letters of the participant's name; text → label or
            # name (placeholders are fine for the MVP).
            if t.kind == SigningTargetKind.SIGNATURE:
                t.filled_value = "signed"
            elif t.kind == SigningTargetKind.DATE:
                t.filled_value = fill_time.date().strftime("%d/%m/%Y")
            elif t.kind == SigningTargetKind.INITIALS:
                t.filled_value = _initials_from(p.name or p.email)
            else:
                t.filled_value = p.name or p.email
            await t.save()
    else:
        stamped_bytes = _stamp_guest_signature_bottom_right(pdf_bytes, raw)

    # Save as a NEW completed_file_url — we don't overwrite the previous
    # version so the audit trail keeps each step's artifact.
    stored = storage_save(stamped_bytes, f"signed-{doc.id}-{uuid4().hex[:10]}.pdf", folder="signed")
    doc.completed_file_url = stored["url"]
    doc.file_size = len(stamped_bytes)
    await doc.save()

    try:
        snap = await record_signature(doc, p)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc

    # If SEQUENTIAL and the next signer was just unlocked, send them their
    # invitation email now.
    if doc.routing_mode == RoutingMode.SEQUENTIAL and not snap.is_complete:
        owner = (
            await User.get_or_none(id=doc.user_id, deleted_at=None)
            if doc.user_id else None
        )
        sender_name = (
            (" ".join(filter(None, [owner.first_name, owner.last_name])).strip()
             or owner.email)
            if owner else "Someone"
        )
        for next_p in await participants_to_notify(doc):
            try:
                await send_collaboration_invite_email(
                    email=next_p.email,
                    document_name=doc.original_file_name or "document",
                    sender_name=sender_name,
                    role=next_p.role.value,
                    invite_url=_invite_url(next_p.invite_token),
                    personal_message=next_p.message,
                )
            except Exception as exc:
                logger.warning(
                    f"sequential rollover email failed for {next_p.email}: {exc}"
                )

    await log_audit(
        user_id=p.user_id,  # may be None for unregistered guests
        action=AuditAction.DOCUMENT_SIGNED,
        entity_type="document",
        entity_id=str(doc.id),
        description=f"Signed by participant {p.email}",
        metadata={"participant_id": str(p.id)},
    )
    # Outbound webhooks. Two fires here: PARTICIPANT_SIGNED (always) and
    # DOCUMENT_COMPLETED when this signature finishes the workflow. Both
    # scoped to the OWNER's user_id so the doc's creator hears about it.
    await dispatch_event(
        WebhookEventType.PARTICIPANT_SIGNED,
        {
            "document_id": str(doc.id),
            "document_name": doc.original_file_name,
            "participant": {
                "id": str(p.id),
                "email": p.email,
                "name": p.name,
                "role": p.role.value,
            },
        },
        user_id=doc.user_id,
    )
    if snap.is_complete:
        await dispatch_event(
            WebhookEventType.DOCUMENT_COMPLETED,
            {
                "document_id": str(doc.id),
                "document_name": doc.original_file_name,
                "completed_at": doc.completed_at.isoformat()
                if doc.completed_at else None,
            },
            user_id=doc.user_id,
        )
    return _build_status_out(doc, snap)


@guest_router.post("/{invite_token}/decline", response_model=WorkflowStatusOut)
async def guest_decline(invite_token: str, payload: DeclineDto):
    doc, p = await _get_participant_by_token(invite_token)
    try:
        snap = await record_decline(doc, p, reason=payload.reason)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc
    await log_audit(
        user_id=p.user_id,
        action=AuditAction.DOCUMENT_SHARED,
        entity_type="document",
        entity_id=str(doc.id),
        description=f"Declined by {p.email}"
        + (f" ({payload.reason})" if payload.reason else ""),
        metadata={"participant_id": str(p.id), "reason": payload.reason},
    )
    await dispatch_event(
        WebhookEventType.PARTICIPANT_DECLINED,
        {
            "document_id": str(doc.id),
            "document_name": doc.original_file_name,
            "participant": {
                "id": str(p.id),
                "email": p.email,
                "role": p.role.value,
            },
            "reason": payload.reason,
        },
        user_id=doc.user_id,
    )
    await dispatch_event(
        WebhookEventType.DOCUMENT_DECLINED,
        {
            "document_id": str(doc.id),
            "document_name": doc.original_file_name,
            "declined_by_email": p.email,
            "reason": payload.reason,
        },
        user_id=doc.user_id,
    )
    return _build_status_out(doc, snap)


@guest_router.post("/{invite_token}/reject", response_model=WorkflowStatusOut)
async def guest_reject(invite_token: str, payload: RejectDto):
    """Reject-back — route the document to a previous or specified signer for fixes.

    Unlike decline, this keeps the workflow alive: the current participant is
    marked REJECTED and the target participant's status resets to INVITED so
    they can re-sign after fixing the flagged issues.
    """
    doc, p = await _get_participant_by_token(invite_token)
    if not await is_participant_actionable(doc, p):
        raise HTTPException(403, "It is not your turn or the workflow is closed.")

    # Resolve the target participant to route back to.
    target: DocumentParticipant | None = None
    if payload.route_to_participant_id:
        target = await DocumentParticipant.get_or_none(
            id=payload.route_to_participant_id,
            document_id=doc.id,
            deleted_at=None,
        )
        if not target:
            raise HTTPException(404, "Target participant not found on this document")
    else:
        # Default: previous signer in sequence_order
        all_signers = await DocumentParticipant.filter(
            document_id=doc.id,
            deleted_at=None,
            sequence_order__lt=p.sequence_order,
        ).order_by("-sequence_order")
        target = all_signers[0] if all_signers else None

    if not target or target.id == p.id:
        raise HTTPException(
            400,
            "No previous participant to route back to. Use decline to halt the workflow.",
        )

    # Mark the rejecting participant as REJECTED.
    p.status = ParticipantStatus.REJECTED
    p.completed_at = datetime.now(timezone.utc)
    await p.save()

    # Reset the target so they can act again.
    target.status = ParticipantStatus.INVITED
    target.completed_at = None  # type: ignore[assignment]
    await target.save()

    # Auto-create a rejection comment so the reason is visible in the thread.
    if payload.reason:
        await DocumentComment.create(
            document_id=doc.id,
            participant_id=p.id,
            author_name=p.name or p.email,
            author_email=p.email,
            body=f"[Rejection] {payload.reason}",
        )

    # Notify the target.
    owner = await User.get_or_none(id=doc.user_id, deleted_at=None) if doc.user_id else None
    sender_name = (
        (" ".join(filter(None, [owner.first_name, owner.last_name])).strip() or owner.email)
        if owner else "Someone"
    )
    try:
        await send_collaboration_invite_email(
            email=target.email,
            document_name=doc.original_file_name or "document",
            sender_name=sender_name,
            role=target.role.value,
            invite_url=_invite_url(target.invite_token),
            personal_message=(
                f"Changes requested by {p.name or p.email}"
                + (f": {payload.reason}" if payload.reason else "")
            ),
        )
    except Exception as exc:
        logger.warning(f"reject-back email failed for {target.email}: {exc}")

    await log_audit(
        user_id=p.user_id,
        action=AuditAction.DOCUMENT_SHARED,
        entity_type="document",
        entity_id=str(doc.id),
        description=f"Rejected by {p.email}, routed back to {target.email}",
        metadata={
            "from_participant": str(p.id),
            "to_participant": str(target.id),
            "reason": payload.reason,
        },
    )

    from app.common.services.workflow import snapshot as _snapshot
    snap = await _snapshot(doc)
    return _build_status_out(doc, snap)


# ---- Guest comment endpoints ------------------------------------------------


def _guest_comment_out(c: DocumentComment, caller_pid: "UUID") -> GuestCommentOut:
    from uuid import UUID as _UUID
    return GuestCommentOut(
        id=c.id,
        document_id=c.document_id,
        participant_id=c.participant_id,
        author_name=c.author_name,
        author_email=c.author_email,
        body=c.body,
        page=c.page,
        x=c.x,
        y=c.y,
        field_key=c.field_key,
        resolved=c.resolved,
        resolved_at=c.resolved_at,
        created_at=c.created_at,
        is_mine=(c.participant_id == caller_pid),
    )


@guest_router.get("/{invite_token}/comments", response_model=list[GuestCommentOut])
async def guest_list_comments(invite_token: str):
    doc, p = await _get_participant_by_token(invite_token)
    rows = await DocumentComment.filter(
        document_id=doc.id, deleted_at=None
    ).order_by("created_at")
    return [_guest_comment_out(c, p.id) for c in rows]


@guest_router.post(
    "/{invite_token}/comments",
    response_model=GuestCommentOut,
    status_code=status.HTTP_201_CREATED,
)
async def guest_add_comment(invite_token: str, payload: GuestCommentCreateDto):
    doc, p = await _get_participant_by_token(invite_token)
    coord_set = sum(v is not None for v in (payload.page, payload.x, payload.y))
    if coord_set not in (0, 3):
        raise HTTPException(400, "Provide all of page/x/y for an anchored comment, or none.")
    c = await DocumentComment.create(
        document_id=doc.id,
        participant_id=p.id,
        author_name=p.name or p.email,
        author_email=p.email,
        body=payload.body.strip(),
        page=payload.page,
        x=payload.x,
        y=payload.y,
        field_key=payload.field_key,
    )
    return _guest_comment_out(c, p.id)


@guest_router.delete(
    "/{invite_token}/comments/{comment_id}",
    response_model=MessageOut,
)
async def guest_delete_comment(invite_token: str, comment_id: "UUID"):
    doc, p = await _get_participant_by_token(invite_token)
    c = await DocumentComment.get_or_none(
        id=comment_id, document_id=doc.id, deleted_at=None
    )
    if not c:
        raise HTTPException(404, "Comment not found")
    if c.participant_id != p.id:
        raise HTTPException(403, "You can only delete your own comments")
    c.deleted_at = datetime.now(timezone.utc)
    await c.save()
    return MessageOut(message="Comment deleted")


# ---- PDF stamping helper for the guest sign flow ---------------------------


def _initials_from(name_or_email: str) -> str:
    """Return up to 3 uppercase initials from a name string.

    "Jane Doe" → "JD". "shadrach@x.com" → "S". Falls back to "?" for empty
    input so the stamper never writes blank text.
    """
    if not name_or_email:
        return "?"
    # Strip the email domain if it's an email.
    base = name_or_email.split("@")[0].replace(".", " ").replace("_", " ")
    parts = [p for p in base.split() if p]
    if not parts:
        return "?"
    letters = "".join(p[0].upper() for p in parts[:3])
    return letters or "?"


def _stamp_at_targets(
    pdf_bytes: bytes,
    sig_png: bytes,
    targets: list[DocumentSigningTarget],
    *,
    participant: DocumentParticipant,
) -> bytes:
    """Apply the participant's signature/initials/date/text to each target.

    SIGNATURE targets receive the uploaded PNG (preserving aspect via
    keep_proportion). INITIALS / DATE / TEXT targets receive computed strings.
    """
    import fitz  # PyMuPDF

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    fill_date = datetime.now(timezone.utc).date().strftime("%d/%m/%Y")
    initials = _initials_from(participant.name or participant.email)
    typed_name = participant.name or participant.email

    for t in targets:
        if t.page < 0 or t.page >= len(doc):
            logger.warning(
                f"target page {t.page} out of range for doc {t.document_id}"
            )
            continue
        page = doc[t.page]
        rect = fitz.Rect(t.x, t.y, t.x + t.width, t.y + t.height)

        if t.kind == SigningTargetKind.SIGNATURE:
            page.insert_image(rect, stream=sig_png, keep_proportion=True)
        else:
            # Text-flavored targets. Choose the string per kind.
            text = (
                fill_date if t.kind == SigningTargetKind.DATE
                else initials if t.kind == SigningTargetKind.INITIALS
                else (t.label or typed_name)
            )
            # Pick a font size that fits the height roughly — leaves 4pt
            # breathing room top/bottom. Cap at 18pt so big boxes don't
            # render absurd text.
            fontsize = min(18.0, max(8.0, t.height - 6))
            # Baseline at the BOTTOM of the rect with descender clearance.
            baseline_y = t.y + t.height - max(2.0, fontsize * 0.35)
            page.insert_text(
                (t.x + 2.0, baseline_y),
                text,
                fontsize=fontsize,
                color=(0, 0, 0),
            )
    out = io.BytesIO()
    doc.save(out, deflate=True)
    doc.close()
    return out.getvalue()


def _stamp_guest_signature_bottom_right(
    pdf_bytes: bytes, sig_png: bytes
) -> bytes:
    """Drop the signature image at the bottom-right of the LAST page.

    Conservative placement that works without the guest having to pick a
    spot — enough for the MVP signing flow. Future work: let guests drag
    their signature onto the page in the editor before submitting.
    """
    import fitz  # PyMuPDF

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if len(doc) == 0:
        raise HTTPException(500, "PDF has no pages")
    page = doc[-1]
    page_w = page.rect.width
    page_h = page.rect.height
    # 180×60 box, 40pt from the right + bottom edges.
    sig_w, sig_h = 180.0, 60.0
    x0 = page_w - sig_w - 40
    y0 = page_h - sig_h - 40
    rect = fitz.Rect(x0, y0, x0 + sig_w, y0 + sig_h)
    page.insert_image(rect, stream=sig_png, keep_proportion=True)
    out = io.BytesIO()
    doc.save(out, deflate=True)
    doc.close()
    return out.getvalue()


# Both routers in one module for tight cohesion; main.py mounts each at its
# own prefix. Re-export the pair under common names.
__all__ = ["owner_router", "guest_router"]


# Module-level alias so the existing pattern (`from app.api.routes import
# workflow; app.include_router(workflow.router, ...)`) keeps working for the
# owner side; we mount the guest router under a different prefix separately.
router = owner_router
