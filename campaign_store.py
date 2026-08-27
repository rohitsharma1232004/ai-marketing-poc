"""Local SQLite persistence for clients, campaigns, and calendar versions.

The store deliberately accepts structured JSON-compatible values only. Uploaded
documents and generated assets belong in external/object storage; callers may
persist identifiers, metadata, and bounded text excerpts here, but not file
bytes.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import unicodedata
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import UUID, uuid4

from content_package import (
    REEL_SCRIPT_FORMATS,
    REEL_SCRIPT_NOT_APPLICABLE,
    REVISION_FIELDS,
    require_supported_calendar_headers,
)
from design_brief import normalize_design_brief


SCHEMA_VERSION = 11
CAMPAIGN_STATUSES = frozenset(
    {
        "generating",
        "generation_unknown",
        "marketing_draft",
        "pending_senior_review",
        "pending_client_review",
        "revision_required",
        "fully_approved",
        # Legacy v1 states remain readable during the staged UI rollout.
        "pending_review",
        "approved",
        "rejected",
        "generation_failed",
    }
)
ALLOWED_STATUS_TRANSITIONS = {
    "generating": frozenset(
        {
            "marketing_draft",
            "pending_senior_review",
            "pending_review",
            "generation_failed",
            "generation_unknown",
        }
    ),
    "generation_unknown": frozenset({"generating"}),
    "marketing_draft": frozenset({"generating", "pending_senior_review"}),
    "pending_senior_review": frozenset({"generating", "marketing_draft"}),
    "pending_client_review": frozenset({"generating"}),
    "revision_required": frozenset({"generating"}),
    "fully_approved": frozenset(),
    "pending_review": frozenset({"approved", "rejected", "generating"}),
    "approved": frozenset(),
    "rejected": frozenset({"generating"}),
    "generation_failed": frozenset({"generating"}),
}
DEFAULT_BUSY_TIMEOUT_MS = 5_000
MAX_JSON_CHARS = 1_000_000
MAX_APPROVER_NAME_CHARS = 200
MAX_APPROVER_EMAIL_CHARS = 320
MAX_APPROVAL_FEEDBACK_CHARS = 5_000
MAX_REVISION_DESCRIPTION_CHARS = 5_000
REVISION_SCOPES = frozenset(
    {"specific_post", "specific_posts", "whole_calendar"}
)
MAX_RECIPIENT_NAME_CHARS = 200
MAX_MANUAL_SHARE_NOTE_CHARS = 2_000
MAX_DEDUPE_KEY_CHARS = 300
MAX_PROVIDER_ID_CHARS = 500
MAX_ERROR_CODE_CHARS = 200
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
E164_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")


class CampaignStoreError(RuntimeError):
    """Base class for persistence errors safe to handle at the app boundary."""


class RecordNotFound(CampaignStoreError):
    """Raised when a requested client or campaign does not exist."""


class StoreConflict(CampaignStoreError):
    """Raised when a stable identifier conflicts with an existing record."""


class InvalidStatusTransition(CampaignStoreError):
    """Raised when a campaign lifecycle transition is not allowed."""


class CampaignStore:
    """Small repository around a caller-selected SQLite database file."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    ) -> None:
        if not isinstance(busy_timeout_ms, int) or isinstance(busy_timeout_ms, bool):
            raise TypeError("busy_timeout_ms must be an integer.")
        if busy_timeout_ms < 1:
            raise ValueError("busy_timeout_ms must be positive.")

        self.busy_timeout_ms = busy_timeout_ms
        self._keeper: sqlite3.Connection | None = None
        raw_path = str(db_path)
        if not raw_path.strip():
            raise ValueError("db_path must not be empty.")

        if raw_path == ":memory:":
            # A shared-cache URI plus a keeper connection lets operation-scoped
            # connections behave like a normal file-backed database in tests.
            self.db_path = raw_path
            self._target = f"file:campaign_store_{uuid4().hex}?mode=memory&cache=shared"
            self._uri = True
            self._keeper = self._new_connection()
        else:
            path = Path(db_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = str(path)
            self._target = self.db_path
            self._uri = False

        self._initialize_schema()

    def close(self) -> None:
        """Release the keeper used by an in-memory store; file stores need no close."""

        if self._keeper is not None:
            self._keeper.close()
            self._keeper = None

    def __enter__(self) -> "CampaignStore":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        self.close()

    def create_or_update_client(
        self,
        name: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        client_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a client or update it by stable UUID/normalized name.

        Supplying an unknown UUID for a name already owned by another UUID is a
        conflict. This avoids silently merging two externally identified clients.
        """

        display_name, normalized_name = _normalize_client_name(name)
        clean_id = _canonical_uuid(client_id, "client_id") if client_id else None
        metadata_value = _require_mapping(metadata, "metadata")
        timestamp = _utc_now()

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            by_id = (
                connection.execute(
                    "SELECT * FROM clients WHERE id = ?", (clean_id,)
                ).fetchone()
                if clean_id
                else None
            )
            by_name = connection.execute(
                "SELECT * FROM clients WHERE normalized_name = ?", (normalized_name,)
            ).fetchone()

            if by_id is not None:
                if by_name is not None and by_name["id"] != by_id["id"]:
                    raise StoreConflict(
                        "That normalized client name belongs to another client ID."
                    )
                record_id = by_id["id"]
                merged_metadata = _deserialize_json(by_id["metadata_json"])
                merged_metadata.update(metadata_value)
                connection.execute(
                    """
                    UPDATE clients
                    SET name = ?, normalized_name = ?, metadata_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        display_name,
                        normalized_name,
                        _serialize_json(merged_metadata, "metadata"),
                        timestamp,
                        record_id,
                    ),
                )
            elif clean_id is not None and by_name is not None:
                raise StoreConflict(
                    "That normalized client name already has a different client ID."
                )
            elif by_name is not None:
                record_id = by_name["id"]
                merged_metadata = _deserialize_json(by_name["metadata_json"])
                merged_metadata.update(metadata_value)
                connection.execute(
                    """
                    UPDATE clients
                    SET name = ?, metadata_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        display_name,
                        _serialize_json(merged_metadata, "metadata"),
                        timestamp,
                        record_id,
                    ),
                )
            else:
                record_id = clean_id or str(uuid4())
                connection.execute(
                    """
                    INSERT INTO clients (
                        id, name, normalized_name, metadata_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record_id,
                        display_name,
                        normalized_name,
                        _serialize_json(metadata_value, "metadata"),
                        timestamp,
                        timestamp,
                    ),
                )
            connection.commit()

        return self.get_client(record_id)

    # Familiar repository naming for callers that prefer "upsert".
    upsert_client = create_or_update_client

    def get_client(self, client_id: str) -> dict[str, Any]:
        clean_id = _canonical_uuid(client_id, "client_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM clients WHERE id = ?", (clean_id,)
            ).fetchone()
        if row is None:
            raise RecordNotFound(f"Client {clean_id} was not found.")
        return _client_from_row(row)

    def create_campaign(
        self,
        client_id: str,
        intake: Mapping[str, Any],
        *,
        external_id: str | None = None,
        request_id: str | None = None,
        campaign_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a campaign in ``generating`` state after local validation."""

        clean_client_id = _canonical_uuid(client_id, "client_id")
        clean_campaign_id = (
            _canonical_uuid(campaign_id, "campaign_id")
            if campaign_id
            else str(uuid4())
        )
        clean_external_id = _optional_identifier(external_id, "external_id")
        clean_request_id = _optional_identifier(request_id, "request_id")
        intake_value = _require_mapping(intake, "intake")
        intake_json = _serialize_json(intake_value, "intake")
        timestamp = _utc_now()

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not _row_exists(connection, "clients", clean_client_id):
                raise RecordNotFound(f"Client {clean_client_id} was not found.")
            try:
                connection.execute(
                    """
                    INSERT INTO campaigns (
                        id, client_id, external_id, request_id, status,
                        intake_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'generating', ?, ?, ?)
                    """,
                    (
                        clean_campaign_id,
                        clean_client_id,
                        clean_external_id,
                        clean_request_id,
                        intake_json,
                        timestamp,
                        timestamp,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise StoreConflict(
                    "The campaign ID or request ID is already in use."
                ) from error
            self._insert_event(
                connection,
                campaign_id=clean_campaign_id,
                event_type="campaign_created",
                details={
                    "external_id": clean_external_id,
                    "request_id": clean_request_id,
                },
                from_status=None,
                to_status="generating",
                timestamp=timestamp,
            )
            connection.commit()

        return self.get_campaign(clean_campaign_id)

    def get_campaign(self, campaign_id: str) -> dict[str, Any]:
        clean_id = _canonical_uuid(campaign_id, "campaign_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM campaigns WHERE id = ?", (clean_id,)
            ).fetchone()
        if row is None:
            raise RecordNotFound(f"Campaign {clean_id} was not found.")
        return _campaign_from_row(row)

    def list_campaigns(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return a bounded newest-first campaign summary including client name."""

        if not isinstance(limit, int) or isinstance(limit, bool):
            raise TypeError("limit must be an integer.")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100.")
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT campaigns.id, campaigns.client_id, campaigns.external_id,
                       campaigns.request_id, campaigns.status,
                       campaigns.created_at, campaigns.updated_at,
                       clients.name AS client_name
                FROM campaigns
                JOIN clients ON clients.id = campaigns.client_id
                ORDER BY campaigns.created_at DESC, campaigns.rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_calendar_version(
        self,
        campaign_id: str,
        headers: Sequence[str],
        rows: Sequence[Any],
        *,
        client_metadata: Mapping[str, Any] | None = None,
        generation_metadata: Mapping[str, Any] | None = None,
        mark_pending_review: bool = False,
        mark_marketing_draft: bool = False,
    ) -> dict[str, Any]:
        """Append an immutable generated calendar version.

        A version may only be added while the campaign is ``generating``. To
        regenerate, transition a review/rejected/failed campaign back first.
        """

        if not isinstance(mark_pending_review, bool):
            raise TypeError("mark_pending_review must be a boolean.")
        if not isinstance(mark_marketing_draft, bool):
            raise TypeError("mark_marketing_draft must be a boolean.")
        if mark_pending_review and mark_marketing_draft:
            raise ValueError(
                "A calendar cannot enter marketing draft and Senior review at once."
            )
        completion_status = (
            "pending_senior_review"
            if mark_pending_review
            else "marketing_draft" if mark_marketing_draft else None
        )
        return self._append_calendar_version(
            campaign_id,
            headers,
            rows,
            client_metadata=client_metadata,
            generation_metadata=generation_metadata,
            allowed_statuses=frozenset({"generating"}),
            invalid_status_message=(
                "Calendar versions can only be saved while a campaign is generating."
            ),
            completion_status=completion_status,
            completion_event_type="generation_succeeded",
        )

    def save_marketing_draft_version(
        self,
        campaign_id: str,
        headers: Sequence[str],
        rows: Sequence[Any],
        *,
        expected_calendar_version_id: str,
        client_metadata: Mapping[str, Any] | None = None,
        generation_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append an immutable marketing edit and keep it out of Senior review.

        Saving while Senior review is pending atomically withdraws that version
        and revokes its active review links, so a reviewer cannot approve stale
        content while the marketing team is editing it.
        """

        clean_expected_id = _canonical_uuid(
            expected_calendar_version_id, "expected_calendar_version_id"
        )
        return self._append_calendar_version(
            campaign_id,
            headers,
            rows,
            client_metadata=client_metadata,
            generation_metadata=generation_metadata,
            allowed_statuses=frozenset(
                {"marketing_draft", "pending_senior_review"}
            ),
            invalid_status_message=(
                "Marketing draft versions can be saved only before a Senior decision."
            ),
            completion_status="marketing_draft",
            completion_event_type="marketing_draft_saved",
            revoke_senior_links=True,
            expected_calendar_version_id=clean_expected_id,
            marketing_edit_only=True,
        )

    def _append_calendar_version(
        self,
        campaign_id: str,
        headers: Sequence[str],
        rows: Sequence[Any],
        *,
        client_metadata: Mapping[str, Any] | None,
        generation_metadata: Mapping[str, Any] | None,
        allowed_statuses: frozenset[str],
        invalid_status_message: str,
        completion_status: str | None,
        completion_event_type: str,
        revoke_senior_links: bool = False,
        expected_calendar_version_id: str | None = None,
        marketing_edit_only: bool = False,
    ) -> dict[str, Any]:
        """Shared atomic append used by generation and marketing draft edits."""

        clean_id = _canonical_uuid(campaign_id, "campaign_id")
        header_values = _validate_headers(headers)
        row_values = _validate_rows(rows)
        client_metadata_value = _require_mapping(client_metadata, "client_metadata")
        generation_metadata_value = _require_mapping(
            generation_metadata, "generation_metadata"
        )
        headers_json = _serialize_json(header_values, "headers")
        rows_json = _serialize_json(row_values, "rows")
        client_metadata_json = _serialize_json(
            client_metadata_value, "client_metadata"
        )
        generation_metadata_json = _serialize_json(
            generation_metadata_value, "generation_metadata"
        )
        content_hash = _calendar_content_hash(
            header_values,
            row_values,
            client_metadata_value,
            generation_metadata_value,
        )
        version_id = str(uuid4())
        timestamp = _utc_now()

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            campaign = connection.execute(
                "SELECT status FROM campaigns WHERE id = ?", (clean_id,)
            ).fetchone()
            if campaign is None:
                raise RecordNotFound(f"Campaign {clean_id} was not found.")
            source_status = campaign["status"]
            if source_status not in allowed_statuses:
                raise InvalidStatusTransition(invalid_status_message)
            latest = connection.execute(
                "SELECT * FROM calendar_versions WHERE campaign_id=? "
                "ORDER BY version DESC LIMIT 1",
                (clean_id,),
            ).fetchone()
            if expected_calendar_version_id is not None and (
                latest is None or latest["id"] != expected_calendar_version_id
            ):
                raise StoreConflict(
                    "The marketing draft changed after it was loaded; refresh and try again."
                )
            if marketing_edit_only:
                if latest is None:
                    raise StoreConflict("The marketing draft has no source version.")
                source_client_metadata = _deserialize_json(
                    latest["client_metadata_json"]
                )
                if (
                    client_metadata is not None
                    and client_metadata_value != source_client_metadata
                ):
                    raise StoreConflict(
                        "Client metadata cannot be changed in a marketing draft."
                    )
                client_metadata_value = source_client_metadata
                client_metadata_json = _serialize_json(
                    client_metadata_value, "client_metadata"
                )
                source_generation_metadata = _deserialize_json(
                    latest["generation_metadata_json"]
                )
                conflicting_metadata = {
                    key
                    for key in generation_metadata_value.keys()
                    & source_generation_metadata.keys()
                    if generation_metadata_value[key]
                    != source_generation_metadata[key]
                }
                if conflicting_metadata:
                    raise StoreConflict(
                        "Generation provenance cannot be replaced in a marketing draft."
                    )
                generation_metadata_value = {
                    **source_generation_metadata,
                    **generation_metadata_value,
                }
                generation_metadata_json = _serialize_json(
                    generation_metadata_value, "generation_metadata"
                )
                _validate_marketing_draft_edit(
                    _deserialize_json(latest["headers_json"]),
                    _deserialize_json(latest["rows_json"]),
                    header_values,
                    row_values,
                )
                content_hash = _calendar_content_hash(
                    header_values,
                    row_values,
                    client_metadata_value,
                    generation_metadata_value,
                )
            next_version = connection.execute(
                """
                SELECT COALESCE(MAX(version), 0) + 1
                FROM calendar_versions
                WHERE campaign_id = ?
                """,
                (clean_id,),
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO calendar_versions (
                    id, campaign_id, version, headers_json, rows_json,
                    client_metadata_json, generation_metadata_json, content_hash,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id,
                    clean_id,
                    next_version,
                    headers_json,
                    rows_json,
                    client_metadata_json,
                    generation_metadata_json,
                    content_hash,
                    timestamp,
                ),
            )
            self._insert_event(
                connection,
                campaign_id=clean_id,
                event_type="calendar_version_saved",
                details={"calendar_version_id": version_id, "version": next_version},
                from_status=source_status,
                to_status=source_status,
                timestamp=timestamp,
            )
            if revoke_senior_links:
                connection.execute(
                    "UPDATE senior_review_links SET status='revoked',revoked_at=? "
                    "WHERE campaign_id=? AND status='pending'",
                    (timestamp, clean_id),
                )
                active_review_ids = [
                    row["id"]
                    for row in connection.execute(
                        "SELECT id FROM review_requests WHERE campaign_id=? "
                        "AND role='senior' AND status IN ('pending','opened')",
                        (clean_id,),
                    ).fetchall()
                ]
                for review_request_id in active_review_ids:
                    connection.execute(
                        "UPDATE review_requests SET status='revoked',revoked_at=? "
                        "WHERE id=?",
                        (timestamp, review_request_id),
                    )
                    connection.execute(
                        "UPDATE review_sessions SET consumed_at=COALESCE(consumed_at,?) "
                        "WHERE review_request_id=?",
                        (timestamp, review_request_id),
                    )
                    connection.execute(
                        "UPDATE notification_outbox SET status='cancelled',updated_at=? "
                        "WHERE review_request_id=? "
                        "AND status IN ('pending','processing')",
                        (timestamp, review_request_id),
                    )
            if completion_status is not None:
                connection.execute(
                    "UPDATE campaigns SET status=?,updated_at=? WHERE id=?",
                    (completion_status, timestamp, clean_id),
                )
                self._insert_event(
                    connection,
                    campaign_id=clean_id,
                    event_type=completion_event_type,
                    details={
                        "calendar_version_id": version_id,
                        "version": next_version,
                    },
                    from_status=source_status,
                    to_status=completion_status,
                    timestamp=timestamp,
                )
            connection.commit()

        return self._get_calendar_version(version_id)

    def complete_generation(
        self,
        campaign_id: str,
        headers: Sequence[str],
        rows: Sequence[Any],
        *,
        client_metadata: Mapping[str, Any] | None = None,
        generation_metadata: Mapping[str, Any] | None = None,
        marketing_draft: bool = False,
    ) -> dict[str, Any]:
        """Atomically save generated content for marketing or Senior review.

        Existing callers continue to submit directly to Senior review. Set
        ``marketing_draft=True`` to insert the professional marketing-team edit
        gate before the content is shared externally.
        """

        if not isinstance(marketing_draft, bool):
            raise TypeError("marketing_draft must be a boolean.")

        return self.save_calendar_version(
            campaign_id,
            headers,
            rows,
            client_metadata=client_metadata,
            generation_metadata=generation_metadata,
            mark_pending_review=not marketing_draft,
            mark_marketing_draft=marketing_draft,
        )

    def submit_marketing_draft_for_review(
        self,
        campaign_id: str,
        calendar_version_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit the latest immutable marketing draft to Senior review."""

        clean_campaign_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_calendar_id = (
            _canonical_uuid(calendar_version_id, "calendar_version_id")
            if calendar_version_id is not None
            else None
        )
        now = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            campaign = connection.execute(
                "SELECT status FROM campaigns WHERE id=?", (clean_campaign_id,)
            ).fetchone()
            if campaign is None:
                raise RecordNotFound(
                    f"Campaign {clean_campaign_id} was not found."
                )
            if campaign["status"] != "marketing_draft":
                raise InvalidStatusTransition(
                    "Only a marketing draft can be submitted to Senior review."
                )
            latest = connection.execute(
                "SELECT * FROM calendar_versions "
                "WHERE campaign_id=? ORDER BY version DESC LIMIT 1",
                (clean_campaign_id,),
            ).fetchone()
            if latest is None:
                raise StoreConflict("The marketing draft has no calendar version.")
            if clean_calendar_id is not None and latest["id"] != clean_calendar_id:
                raise StoreConflict(
                    "Only the latest marketing draft can be submitted to Senior review."
                )
            calculated_hash = _calendar_content_hash(
                _deserialize_json(latest["headers_json"]),
                _deserialize_json(latest["rows_json"]),
                _deserialize_json(latest["client_metadata_json"]),
                _deserialize_json(latest["generation_metadata_json"]),
            )
            if calculated_hash != latest["content_hash"]:
                raise StoreConflict(
                    "The latest marketing draft no longer matches its stored hash."
                )
            connection.execute(
                "UPDATE campaigns SET status='pending_senior_review',updated_at=? "
                "WHERE id=?",
                (now, clean_campaign_id),
            )
            self._insert_event(
                connection,
                campaign_id=clean_campaign_id,
                event_type="marketing_draft_submitted",
                details={
                    "calendar_version_id": latest["id"],
                    "version": latest["version"],
                    "content_hash": latest["content_hash"],
                },
                from_status="marketing_draft",
                to_status="pending_senior_review",
                timestamp=now,
            )
            connection.commit()
        return self.get_campaign(clean_campaign_id)

    # Descriptive alias used by review-oriented UI integrations.
    save_calendar_for_review = complete_generation

    def get_latest_calendar(self, campaign_id: str) -> dict[str, Any] | None:
        clean_id = _canonical_uuid(campaign_id, "campaign_id")
        with self._connection() as connection:
            if not _row_exists(connection, "campaigns", clean_id):
                raise RecordNotFound(f"Campaign {clean_id} was not found.")
            row = connection.execute(
                """
                SELECT * FROM calendar_versions
                WHERE campaign_id = ?
                ORDER BY version DESC
                LIMIT 1
                """,
                (clean_id,),
            ).fetchone()
        return _calendar_from_row(row) if row is not None else None

    def list_calendar_versions(self, campaign_id: str) -> list[dict[str, Any]]:
        clean_id = _canonical_uuid(campaign_id, "campaign_id")
        with self._connection() as connection:
            if not _row_exists(connection, "campaigns", clean_id):
                raise RecordNotFound(f"Campaign {clean_id} was not found.")
            rows = connection.execute(
                """
                SELECT * FROM calendar_versions
                WHERE campaign_id = ?
                ORDER BY version ASC
                """,
                (clean_id,),
            ).fetchall()
        return [_calendar_from_row(row) for row in rows]

    def record_approval(
        self,
        campaign_id: str,
        calendar_version_id: str,
        role: str,
        decision: str,
        approver_name: str,
        approver_email: str,
        feedback: str = "",
        *,
        senior_is_final: bool = False,
    ) -> dict[str, Any]:
        """Append one version-bound decision and advance review atomically.

        A senior must decide first. Only a senior approval opens client review;
        either rejection sends the campaign to revision. Decisions are immutable,
        and the stored digest is recomputed before every decision so a modified
        calendar record cannot be approved under its original hash.
        """

        if not isinstance(senior_is_final, bool):
            raise TypeError("senior_is_final must be a boolean.")

        clean_campaign_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_version_id = _canonical_uuid(
            calendar_version_id, "calendar_version_id"
        )
        clean_role = _approval_choice(role, "role", {"senior", "client"})
        clean_decision = _approval_choice(
            decision, "decision", {"approved", "rejected"}
        )
        clean_name = _required_text(
            approver_name, "approver_name", max_length=MAX_APPROVER_NAME_CHARS
        )
        clean_email = _required_text(
            approver_email, "approver_email", max_length=MAX_APPROVER_EMAIL_CHARS
        )
        clean_feedback = _bounded_optional_text(
            feedback, "feedback", max_length=MAX_APPROVAL_FEEDBACK_CHARS
        )
        timestamp = _utc_now()
        approval_id = str(uuid4())

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            campaign = connection.execute(
                "SELECT status FROM campaigns WHERE id = ?",
                (clean_campaign_id,),
            ).fetchone()
            if campaign is None:
                raise RecordNotFound(
                    f"Campaign {clean_campaign_id} was not found."
                )

            version = connection.execute(
                """
                SELECT * FROM calendar_versions
                WHERE id = ? AND campaign_id = ?
                """,
                (clean_version_id, clean_campaign_id),
            ).fetchone()
            if version is None:
                raise RecordNotFound(
                    "That calendar version does not belong to this campaign."
                )
            latest_version = connection.execute(
                """
                SELECT id FROM calendar_versions
                WHERE campaign_id = ?
                ORDER BY version DESC
                LIMIT 1
                """,
                (clean_campaign_id,),
            ).fetchone()
            if latest_version is None or latest_version["id"] != clean_version_id:
                raise StoreConflict(
                    "Only the latest calendar version can receive a decision."
                )

            duplicate = connection.execute(
                """
                SELECT 1 FROM approvals
                WHERE campaign_id = ? AND calendar_version_id = ? AND role = ?
                """,
                (clean_campaign_id, clean_version_id, clean_role),
            ).fetchone()
            if duplicate is not None:
                raise StoreConflict(
                    f"The {clean_role} decision for this calendar version already exists."
                )

            calculated_hash = _calendar_content_hash(
                _deserialize_json(version["headers_json"]),
                _deserialize_json(version["rows_json"]),
                _deserialize_json(version["client_metadata_json"]),
                _deserialize_json(version["generation_metadata_json"]),
            )
            if calculated_hash != version["content_hash"]:
                raise StoreConflict(
                    "The calendar content no longer matches its stored hash."
                )

            old_status = campaign["status"]
            if old_status in {"approved", "fully_approved"}:
                raise InvalidStatusTransition(
                    "A fully approved campaign cannot receive another decision."
                )
            if clean_role == "senior":
                if old_status not in {"pending_senior_review", "pending_review"}:
                    raise InvalidStatusTransition(
                        "A senior decision is only allowed during senior review."
                    )
                new_status = (
                    ("fully_approved" if senior_is_final else "pending_client_review")
                    if clean_decision == "approved"
                    else "revision_required"
                )
            else:
                if senior_is_final:
                    raise ValueError(
                        "senior_is_final can only be used for a senior decision."
                    )
                if old_status != "pending_client_review":
                    raise InvalidStatusTransition(
                        "A client decision requires prior senior approval."
                    )
                senior_approval = connection.execute(
                    """
                    SELECT content_hash FROM approvals
                    WHERE campaign_id = ? AND calendar_version_id = ?
                      AND role = 'senior' AND decision = 'approved'
                    """,
                    (clean_campaign_id, clean_version_id),
                ).fetchone()
                if (
                    senior_approval is None
                    or senior_approval["content_hash"] != calculated_hash
                ):
                    raise InvalidStatusTransition(
                        "Client review requires a hash-matched senior approval."
                    )
                new_status = (
                    "fully_approved"
                    if clean_decision == "approved"
                    else "revision_required"
                )

            try:
                connection.execute(
                    """
                    INSERT INTO approvals (
                        id, campaign_id, calendar_version_id, role, decision,
                        approver_name, approver_email, approver_phone_e164,
                        identity_channel, review_request_id, feedback,
                        content_hash, decided_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL,
                              'local_self_reported', NULL, ?, ?, ?)
                    """,
                    (
                        approval_id,
                        clean_campaign_id,
                        clean_version_id,
                        clean_role,
                        clean_decision,
                        clean_name,
                        clean_email,
                        clean_feedback,
                        calculated_hash,
                        timestamp,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise StoreConflict(
                    f"The {clean_role} decision for this calendar version already exists."
                ) from error
            connection.execute(
                "UPDATE campaigns SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, timestamp, clean_campaign_id),
            )
            # Deliberately omit reviewer PII and feedback from the duplicate audit
            # stream. Those values live only in the access-controlled approval row.
            self._insert_event(
                connection,
                campaign_id=clean_campaign_id,
                event_type="approval_recorded",
                details={
                    "approval_id": approval_id,
                    "calendar_version_id": clean_version_id,
                    "role": clean_role,
                    "decision": clean_decision,
                    "content_hash": calculated_hash,
                },
                from_status=old_status,
                to_status=new_status,
                timestamp=timestamp,
            )
            connection.commit()

        return self._get_approval(approval_id)

    def list_approvals(self, campaign_id: str) -> list[dict[str, Any]]:
        """Return every immutable approval decision for a campaign in order."""

        clean_id = _canonical_uuid(campaign_id, "campaign_id")
        with self._connection() as connection:
            if not _row_exists(connection, "campaigns", clean_id):
                raise RecordNotFound(f"Campaign {clean_id} was not found.")
            rows = connection.execute(
                """
                SELECT * FROM approvals
                WHERE campaign_id = ?
                ORDER BY decided_at ASC, rowid ASC
                """,
                (clean_id,),
            ).fetchall()
        return [_approval_from_row(row) for row in rows]

    def get_campaign_review_bundle(self, campaign_id: str) -> dict[str, Any]:
        """Return campaign state, latest calendar, and its approval audit trail."""

        clean_id = _canonical_uuid(campaign_id, "campaign_id")
        with self._connection() as connection:
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id = ?", (clean_id,)
            ).fetchone()
            if campaign is None:
                raise RecordNotFound(f"Campaign {clean_id} was not found.")
            calendar = connection.execute(
                """
                SELECT * FROM calendar_versions
                WHERE campaign_id = ?
                ORDER BY version DESC
                LIMIT 1
                """,
                (clean_id,),
            ).fetchone()
            approvals = connection.execute(
                """
                SELECT * FROM approvals
                WHERE campaign_id = ?
                ORDER BY decided_at ASC, rowid ASC
                """,
                (clean_id,),
            ).fetchall()
        return {
            "campaign": _campaign_from_row(campaign),
            "latest_calendar": (
                _calendar_from_row(calendar) if calendar is not None else None
            ),
            "approvals": [_approval_from_row(row) for row in approvals],
        }

    def save_design_briefs(
        self,
        campaign_id: str,
        calendar_version_id: str,
        content_hash: str,
        briefs: Sequence[Mapping[str, Any]],
        *,
        generation_metadata: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Persist one complete design-brief set for a final Senior-approved version."""

        clean_campaign_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_calendar_id = _canonical_uuid(
            calendar_version_id, "calendar_version_id"
        )
        clean_hash = _sha256_hash(content_hash, "content_hash")
        if isinstance(briefs, (str, bytes, bytearray)) or not isinstance(briefs, Sequence):
            raise TypeError("briefs must be a sequence of design brief objects.")
        brief_values = list(briefs)
        if not brief_values:
            raise ValueError("briefs must not be empty.")
        metadata = _require_mapping(generation_metadata, "generation_metadata")
        metadata_json = _serialize_json(metadata, "generation_metadata")
        now = _utc_now()

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (clean_campaign_id,)
            ).fetchone()
            if campaign is None:
                raise RecordNotFound(f"Campaign {clean_campaign_id} was not found.")
            if campaign["status"] not in {"fully_approved", "approved"}:
                raise InvalidStatusTransition(
                    "Design briefs can be generated only after final Senior approval."
                )
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (clean_calendar_id, clean_campaign_id),
            ).fetchone()
            if calendar is None:
                raise RecordNotFound(
                    "That calendar version does not belong to this campaign."
                )
            latest = connection.execute(
                "SELECT id FROM calendar_versions WHERE campaign_id=? "
                "ORDER BY version DESC LIMIT 1",
                (clean_campaign_id,),
            ).fetchone()
            if latest is None or latest["id"] != clean_calendar_id:
                raise StoreConflict(
                    "Design briefs can be generated only for the latest content version."
                )
            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if calculated_hash != calendar["content_hash"]:
                raise StoreConflict(
                    "The approved content no longer matches its stored hash."
                )
            if calculated_hash != clean_hash:
                raise StoreConflict(
                    "The design brief request does not match the approved content hash."
                )
            senior_approval = connection.execute(
                "SELECT 1 FROM approvals WHERE campaign_id=? AND calendar_version_id=? "
                "AND role='senior' AND decision='approved' AND content_hash=?",
                (clean_campaign_id, clean_calendar_id, calculated_hash),
            ).fetchone()
            if senior_approval is None:
                raise InvalidStatusTransition(
                    "A hash-matched Senior approval is required before design briefs."
                )

            headers = list(
                require_supported_calendar_headers(
                    _deserialize_json(calendar["headers_json"])
                )
            )
            stored_rows = _deserialize_json(calendar["rows_json"])
            content_rows = [
                (row_index, row)
                for row_index, row in enumerate(stored_rows)
                if isinstance(row, list) and len(row) == len(headers)
            ]
            if len(brief_values) != len(content_rows):
                raise ValueError(
                    "Design brief count must match the approved post count."
                )
            duplicate = connection.execute(
                "SELECT 1 FROM design_briefs WHERE campaign_id=? AND calendar_version_id=? "
                "LIMIT 1",
                (clean_campaign_id, clean_calendar_id),
            ).fetchone()
            if duplicate is not None:
                raise StoreConflict(
                    "Design briefs already exist for this approved content version."
                )

            format_index = headers.index("Format")
            for post_number, (raw_brief, (row_index, row)) in enumerate(
                zip(brief_values, content_rows), start=1
            ):
                normalized_brief = normalize_design_brief(
                    raw_brief,
                    expected_post_number=post_number,
                    expected_format=str(row[format_index]),
                )
                connection.execute(
                    """
                    INSERT INTO design_briefs (
                        id,campaign_id,calendar_version_id,content_hash,
                        post_number,row_index,format,brief_version,
                        parent_design_brief_id,revision_type,revision_note,brief_json,
                        generation_metadata_json,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        str(uuid4()),
                        clean_campaign_id,
                        clean_calendar_id,
                        calculated_hash,
                        post_number,
                        row_index,
                        normalized_brief["format"],
                        1,
                        None,
                        "generated",
                        "",
                        _serialize_json(normalized_brief, "design_brief"),
                        metadata_json,
                        now,
                    ),
                )

            event_details = {
                "calendar_version_id": clean_calendar_id,
                "content_hash": calculated_hash,
                "brief_count": len(brief_values),
            }
            for key in ("request_id", "provider", "model"):
                if metadata.get(key) not in (None, ""):
                    event_details[key] = metadata[key]
            self._insert_event(
                connection,
                campaign_id=clean_campaign_id,
                event_type="design_briefs_generated",
                details=event_details,
                from_status=campaign["status"],
                to_status=campaign["status"],
                timestamp=now,
            )
            connection.commit()

        return self.list_design_briefs(clean_campaign_id, clean_calendar_id)

    def revise_design_brief(
        self,
        campaign_id: str,
        calendar_version_id: str,
        content_hash: str,
        post_number: int,
        brief: Mapping[str, Any],
        *,
        expected_brief_id: str,
        expected_brief_version: int | None = None,
        revision_type: str = "manual_edit",
        revision_note: str = "",
        generation_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append one optimistic, immutable design-brief revision.

        A brief becomes operational source material as soon as a creative is
        created from it. Revisions are therefore blocked once any creative
        history exists for the post; callers must revise the brief first.
        """

        clean_campaign_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_calendar_id = _canonical_uuid(
            calendar_version_id, "calendar_version_id"
        )
        clean_hash = _sha256_hash(content_hash, "content_hash")
        if (
            not isinstance(post_number, int)
            or isinstance(post_number, bool)
            or post_number < 1
        ):
            raise ValueError("post_number must be a positive integer.")
        clean_expected_id = _canonical_uuid(
            expected_brief_id, "expected_brief_id"
        )
        if expected_brief_version is not None and (
            not isinstance(expected_brief_version, int)
            or isinstance(expected_brief_version, bool)
            or expected_brief_version < 1
        ):
            raise ValueError("expected_brief_version must be a positive integer.")
        clean_revision_type = _approval_choice(
            revision_type,
            "revision_type",
            {"manual_edit", "regenerated"},
        )
        clean_revision_note = _bounded_optional_text(
            revision_note, "revision_note", max_length=2_000
        )
        metadata = _require_mapping(generation_metadata, "generation_metadata")
        metadata_json = _serialize_json(metadata, "generation_metadata")
        now = _utc_now()
        new_brief_id = str(uuid4())

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (clean_campaign_id,)
            ).fetchone()
            if campaign is None:
                raise RecordNotFound(
                    f"Campaign {clean_campaign_id} was not found."
                )
            if campaign["status"] not in {"fully_approved", "approved"}:
                raise InvalidStatusTransition(
                    "Design briefs can be revised only after final Senior approval."
                )
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (clean_calendar_id, clean_campaign_id),
            ).fetchone()
            if calendar is None:
                raise RecordNotFound(
                    "That calendar version does not belong to this campaign."
                )
            latest_calendar = connection.execute(
                "SELECT id FROM calendar_versions WHERE campaign_id=? "
                "ORDER BY version DESC LIMIT 1",
                (clean_campaign_id,),
            ).fetchone()
            if latest_calendar is None or latest_calendar["id"] != clean_calendar_id:
                raise StoreConflict(
                    "Design briefs can be revised only for the latest content version."
                )
            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if calculated_hash != calendar["content_hash"]:
                raise StoreConflict(
                    "The approved content no longer matches its stored hash."
                )
            if calculated_hash != clean_hash:
                raise StoreConflict(
                    "The design brief revision does not match the approved content hash."
                )
            if connection.execute(
                "SELECT 1 FROM approvals WHERE campaign_id=? "
                "AND calendar_version_id=? AND role='senior' "
                "AND decision='approved' AND content_hash=?",
                (clean_campaign_id, clean_calendar_id, calculated_hash),
            ).fetchone() is None:
                raise InvalidStatusTransition(
                    "A hash-matched Senior approval is required before revising briefs."
                )
            latest_brief = connection.execute(
                "SELECT * FROM design_briefs WHERE campaign_id=? "
                "AND calendar_version_id=? AND post_number=? "
                "ORDER BY brief_version DESC LIMIT 1",
                (clean_campaign_id, clean_calendar_id, post_number),
            ).fetchone()
            if latest_brief is None:
                raise RecordNotFound(
                    "Generate this post's Design Brief before revising it."
                )
            if latest_brief["id"] != clean_expected_id or (
                expected_brief_version is not None
                and latest_brief["brief_version"] != expected_brief_version
            ):
                raise StoreConflict(
                    "The Design Brief changed after it was loaded; refresh and try again."
                )
            if connection.execute(
                "SELECT 1 FROM creative_assets WHERE campaign_id=? "
                "AND calendar_version_id=? AND post_number=? LIMIT 1",
                (clean_campaign_id, clean_calendar_id, post_number),
            ).fetchone() is not None:
                raise StoreConflict(
                    "A Design Brief cannot be revised after creative work has started "
                    "for that post."
                )
            headers = list(
                require_supported_calendar_headers(
                    _deserialize_json(calendar["headers_json"])
                )
            )
            stored_rows = _deserialize_json(calendar["rows_json"])
            content_rows = [
                (row_index, row)
                for row_index, row in enumerate(stored_rows)
                if isinstance(row, list) and len(row) == len(headers)
            ]
            if post_number > len(content_rows):
                raise ValueError("The selected post is outside this calendar version.")
            expected_row_index, content_row = content_rows[post_number - 1]
            if expected_row_index != latest_brief["row_index"]:
                raise StoreConflict(
                    "The Design Brief no longer matches its source post."
                )
            normalized_brief = normalize_design_brief(
                brief,
                expected_post_number=post_number,
                expected_format=str(content_row[headers.index("Format")]),
            )
            if normalized_brief == _deserialize_json(latest_brief["brief_json"]):
                raise StoreConflict("The revised Design Brief has no changes to save.")
            next_version = latest_brief["brief_version"] + 1
            connection.execute(
                """
                INSERT INTO design_briefs (
                    id,campaign_id,calendar_version_id,content_hash,
                    post_number,row_index,format,brief_version,
                    parent_design_brief_id,revision_type,revision_note,brief_json,
                    generation_metadata_json,created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    new_brief_id,
                    clean_campaign_id,
                    clean_calendar_id,
                    calculated_hash,
                    post_number,
                    expected_row_index,
                    normalized_brief["format"],
                    next_version,
                    latest_brief["id"],
                    clean_revision_type,
                    clean_revision_note,
                    _serialize_json(normalized_brief, "design_brief"),
                    metadata_json,
                    now,
                ),
            )
            self._insert_event(
                connection,
                campaign_id=clean_campaign_id,
                event_type="design_brief_revised",
                details={
                    "design_brief_id": new_brief_id,
                    "parent_design_brief_id": latest_brief["id"],
                    "calendar_version_id": clean_calendar_id,
                    "post_number": post_number,
                    "brief_version": next_version,
                    "revision_type": clean_revision_type,
                    "content_hash": calculated_hash,
                },
                from_status=campaign["status"],
                to_status=campaign["status"],
                timestamp=now,
            )
            revised = connection.execute(
                "SELECT * FROM design_briefs WHERE id=?", (new_brief_id,)
            ).fetchone()
            connection.commit()
        return _design_brief_from_row(revised)

    # Alternative name used by integrations that treat every edit as a save.
    save_design_brief_revision = revise_design_brief

    def list_design_briefs(
        self,
        campaign_id: str,
        calendar_version_id: str,
        *,
        latest_only: bool = True,
    ) -> list[dict[str, Any]]:
        """Return latest briefs by default, or immutable per-post history."""

        if not isinstance(latest_only, bool):
            raise TypeError("latest_only must be a boolean.")

        clean_campaign_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_calendar_id = _canonical_uuid(
            calendar_version_id, "calendar_version_id"
        )
        with self._connection() as connection:
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (clean_calendar_id, clean_campaign_id),
            ).fetchone()
            if calendar is None:
                raise RecordNotFound(
                    "That calendar version does not belong to this campaign."
                )
            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if calculated_hash != calendar["content_hash"]:
                raise StoreConflict(
                    "The content version no longer matches its stored hash."
                )
            if latest_only:
                rows = connection.execute(
                    "SELECT brief.* FROM design_briefs AS brief "
                    "WHERE brief.campaign_id=? AND brief.calendar_version_id=? "
                    "AND NOT EXISTS (SELECT 1 FROM design_briefs AS newer "
                    "WHERE newer.campaign_id=brief.campaign_id "
                    "AND newer.calendar_version_id=brief.calendar_version_id "
                    "AND newer.post_number=brief.post_number "
                    "AND newer.brief_version>brief.brief_version) "
                    "ORDER BY brief.post_number ASC",
                    (clean_campaign_id, clean_calendar_id),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM design_briefs WHERE campaign_id=? "
                    "AND calendar_version_id=? "
                    "ORDER BY post_number ASC,brief_version ASC",
                    (clean_campaign_id, clean_calendar_id),
                ).fetchall()
        results = [_design_brief_from_row(row) for row in rows]
        if any(item["content_hash"] != calculated_hash for item in results):
            raise StoreConflict(
                "Stored design briefs do not match the approved content hash."
            )
        return results

    def list_design_brief_history(
        self, campaign_id: str, calendar_version_id: str
    ) -> list[dict[str, Any]]:
        """Return every immutable design-brief version in stable order."""

        return self.list_design_briefs(
            campaign_id, calendar_version_id, latest_only=False
        )

    # Explicit name for callers that prefer not to rely on the default flag.
    list_latest_design_briefs = list_design_briefs


    def save_creative_asset(
        self,
        campaign_id: str,
        calendar_version_id: str,
        content_hash: str,
        post_number: int,
        *,
        file_name: str,
        mime_type: str,
        storage_path: str,
        file_sha256: str,
        file_size: int,
        source_type: str = "manual_upload",
        design_prompt: str = "",
        source_provider: str = "",
        source_model: str = "",
        source_request_id: str = "",
        source_metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append one immutable creative version for an approved post and design brief."""

        clean_campaign_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_calendar_id = _canonical_uuid(calendar_version_id, "calendar_version_id")
        clean_hash = _sha256_hash(content_hash, "content_hash")
        if not isinstance(post_number, int) or isinstance(post_number, bool) or post_number < 1:
            raise ValueError("post_number must be a positive integer.")
        clean_name = _required_text(file_name, "file_name", max_length=300)
        clean_mime = _required_text(mime_type, "mime_type", max_length=120).lower()
        clean_storage = _required_text(storage_path, "storage_path", max_length=1200)
        clean_file_hash = _sha256_hash(file_sha256, "file_sha256")
        if not isinstance(file_size, int) or isinstance(file_size, bool) or file_size < 1:
            raise ValueError("file_size must be a positive integer.")
        if file_size > 12 * 1024 * 1024:
            raise ValueError("Creative file must be 12 MB or smaller.")
        clean_source = _approval_choice(
            source_type, "source_type", {"manual_upload", "ai_generated"}
        )
        clean_prompt = _bounded_optional_text(
            design_prompt, "design_prompt", max_length=12_000
        )
        clean_provider = _bounded_optional_text(
            source_provider, "source_provider", max_length=120
        ).lower()
        clean_model = _bounded_optional_text(
            source_model, "source_model", max_length=300
        )
        clean_request_id = _bounded_optional_text(
            source_request_id, "source_request_id", max_length=300
        )
        source_metadata_value = _require_mapping(source_metadata, "source_metadata")
        if clean_source == "manual_upload" and not clean_provider:
            clean_provider = "manual"
        elif clean_source == "ai_generated" and not clean_provider:
            clean_provider = "ai"
        now = _utc_now()
        asset_id = str(uuid4())

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (clean_campaign_id,)
            ).fetchone()
            if campaign is None:
                raise RecordNotFound(f"Campaign {clean_campaign_id} was not found.")
            if campaign["status"] not in {"fully_approved", "approved"}:
                raise InvalidStatusTransition(
                    "Creative assets can be added only after final Senior content approval."
                )
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (clean_calendar_id, clean_campaign_id),
            ).fetchone()
            if calendar is None:
                raise RecordNotFound("That calendar version does not belong to this campaign.")
            latest = connection.execute(
                "SELECT id FROM calendar_versions WHERE campaign_id=? ORDER BY version DESC LIMIT 1",
                (clean_campaign_id,),
            ).fetchone()
            if latest is None or latest["id"] != clean_calendar_id:
                raise StoreConflict("Creative assets can be added only to the latest content version.")
            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if calculated_hash != calendar["content_hash"] or calculated_hash != clean_hash:
                raise StoreConflict("The creative upload does not match the approved content hash.")
            senior_approval = connection.execute(
                "SELECT 1 FROM approvals WHERE campaign_id=? AND calendar_version_id=? "
                "AND role='senior' AND decision='approved' AND content_hash=?",
                (clean_campaign_id, clean_calendar_id, calculated_hash),
            ).fetchone()
            if senior_approval is None:
                raise InvalidStatusTransition(
                    "A hash-matched Senior content approval is required before creative upload."
                )
            design_brief = connection.execute(
                "SELECT * FROM design_briefs WHERE campaign_id=? AND calendar_version_id=? "
                "AND post_number=? AND content_hash=? "
                "ORDER BY brief_version DESC LIMIT 1",
                (clean_campaign_id, clean_calendar_id, post_number, calculated_hash),
            ).fetchone()
            if design_brief is None:
                raise InvalidStatusTransition(
                    "Generate the approved post's Design Brief before uploading a creative."
                )
            latest_existing = connection.execute(
                "SELECT * FROM creative_assets WHERE campaign_id=? AND calendar_version_id=? "
                "AND post_number=? ORDER BY asset_version DESC LIMIT 1",
                (clean_campaign_id, clean_calendar_id, post_number),
            ).fetchone()
            if latest_existing is not None and latest_existing["file_sha256"] == clean_file_hash:
                raise StoreConflict(
                    "This exact creative file is already the latest version for this post."
                )
            # A replacement creative invalidates every still-pending link for the prior version.
            connection.execute(
                "UPDATE design_review_links SET status='revoked',revoked_at=? "
                "WHERE campaign_id=? AND calendar_version_id=? AND post_number=? "
                "AND status='pending'",
                (now, clean_campaign_id, clean_calendar_id, post_number),
            )
            next_version = connection.execute(
                "SELECT COALESCE(MAX(asset_version),0)+1 FROM creative_assets "
                "WHERE campaign_id=? AND calendar_version_id=? AND post_number=?",
                (clean_campaign_id, clean_calendar_id, post_number),
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO creative_assets (
                    id,campaign_id,calendar_version_id,content_hash,design_brief_id,
                    post_number,row_index,format,asset_version,source_type,file_name,
                    mime_type,storage_path,file_sha256,file_size,design_prompt,
                    source_provider,source_model,source_request_id,source_metadata_json,created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    asset_id, clean_campaign_id, clean_calendar_id, calculated_hash,
                    design_brief["id"], post_number, design_brief["row_index"],
                    design_brief["format"], next_version, clean_source, clean_name,
                    clean_mime, clean_storage, clean_file_hash, file_size, clean_prompt,
                    clean_provider, clean_model, clean_request_id,
                    _serialize_json(source_metadata_value, "source_metadata"), now,
                ),
            )
            self._insert_event(
                connection,
                campaign_id=clean_campaign_id,
                event_type="creative_asset_uploaded",
                details={
                    "creative_asset_id": asset_id,
                    "calendar_version_id": clean_calendar_id,
                    "post_number": post_number,
                    "asset_version": next_version,
                    "source_type": clean_source,
                    "source_provider": clean_provider,
                    "source_model": clean_model,
                    "source_request_id": clean_request_id,
                    "file_sha256": clean_file_hash,
                },
                from_status=campaign["status"],
                to_status=campaign["status"],
                timestamp=now,
            )
            row = connection.execute(
                "SELECT * FROM creative_assets WHERE id=?", (asset_id,)
            ).fetchone()
            connection.commit()
        return _creative_asset_from_row(row)

    def get_creative_asset(self, creative_asset_id: str) -> dict[str, Any]:
        clean_id = _canonical_uuid(creative_asset_id, "creative_asset_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM creative_assets WHERE id=?", (clean_id,)
            ).fetchone()
        if row is None:
            raise RecordNotFound(f"Creative asset {clean_id} was not found.")
        return _creative_asset_from_row(row)

    def list_latest_creative_assets(
        self, campaign_id: str, calendar_version_id: str
    ) -> list[dict[str, Any]]:
        """Return the newest creative for each post plus its latest review decision."""

        clean_campaign_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_calendar_id = _canonical_uuid(calendar_version_id, "calendar_version_id")
        with self._connection() as connection:
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (clean_calendar_id, clean_campaign_id),
            ).fetchone()
            if calendar is None:
                raise RecordNotFound("That calendar version does not belong to this campaign.")
            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if calculated_hash != calendar["content_hash"]:
                raise StoreConflict("The content version no longer matches its stored hash.")
            rows = connection.execute(
                "SELECT * FROM creative_assets WHERE campaign_id=? AND calendar_version_id=? "
                "ORDER BY post_number ASC,asset_version DESC",
                (clean_campaign_id, clean_calendar_id),
            ).fetchall()
            selected: dict[int, sqlite3.Row] = {}
            for row in rows:
                selected.setdefault(int(row["post_number"]), row)
            results = []
            for post_number in sorted(selected):
                asset_row = selected[post_number]
                if asset_row["content_hash"] != calculated_hash:
                    raise StoreConflict("A creative asset does not match the approved content hash.")
                approval = connection.execute(
                    "SELECT * FROM design_approvals WHERE creative_asset_id=?",
                    (asset_row["id"],),
                ).fetchone()
                active_link = connection.execute(
                    "SELECT expires_at FROM design_review_links WHERE creative_asset_id=? "
                    "AND status='pending' AND expires_at>? ORDER BY created_at DESC LIMIT 1",
                    (asset_row["id"], _utc_now()),
                ).fetchone()
                item = _creative_asset_from_row(asset_row)
                item["latest_decision"] = approval["decision"] if approval else None
                item["design_feedback"] = approval["feedback"] if approval else ""
                item["design_change_fields"] = (
                    _deserialize_json(approval["change_fields_json"]) if approval else []
                )
                item["design_approver_name"] = approval["approver_name"] if approval else ""
                item["design_approver_email"] = approval["approver_email"] if approval else ""
                item["design_decided_at"] = approval["decided_at"] if approval else ""
                item["active_review_link"] = active_link is not None
                item["active_review_expires_at"] = active_link["expires_at"] if active_link else ""
                results.append(item)
        return results

    def create_design_review_link(
        self,
        creative_asset_id: str,
        token_hash: str,
        expires_at: str,
    ) -> dict[str, Any]:
        """Create or replace a secure review link for the latest creative version."""

        clean_asset_id = _canonical_uuid(creative_asset_id, "creative_asset_id")
        clean_token_hash = _sha256_hash(token_hash, "token_hash")
        clean_expires = _future_utc_timestamp(expires_at, "expires_at")
        now = _utc_now()
        link_id = str(uuid4())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            asset = connection.execute(
                "SELECT * FROM creative_assets WHERE id=?", (clean_asset_id,)
            ).fetchone()
            if asset is None:
                raise RecordNotFound(f"Creative asset {clean_asset_id} was not found.")
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (asset["campaign_id"],)
            ).fetchone()
            if campaign is None or campaign["status"] not in {"fully_approved", "approved"}:
                raise InvalidStatusTransition(
                    "Design review requires final Senior content approval."
                )
            latest_calendar = connection.execute(
                "SELECT id FROM calendar_versions WHERE campaign_id=? ORDER BY version DESC LIMIT 1",
                (asset["campaign_id"],),
            ).fetchone()
            if latest_calendar is None or latest_calendar["id"] != asset["calendar_version_id"]:
                raise StoreConflict("Only the latest content version can enter design review.")
            latest_asset = connection.execute(
                "SELECT id FROM creative_assets WHERE campaign_id=? AND calendar_version_id=? "
                "AND post_number=? ORDER BY asset_version DESC LIMIT 1",
                (asset["campaign_id"], asset["calendar_version_id"], asset["post_number"]),
            ).fetchone()
            if latest_asset is None or latest_asset["id"] != clean_asset_id:
                raise StoreConflict("Only the latest creative version can enter design review.")
            decided = connection.execute(
                "SELECT 1 FROM design_approvals WHERE creative_asset_id=?",
                (clean_asset_id,),
            ).fetchone()
            if decided is not None:
                raise StoreConflict("This creative version already has a Senior design decision.")
            connection.execute(
                "UPDATE design_review_links SET status='revoked',revoked_at=? "
                "WHERE campaign_id=? AND calendar_version_id=? AND post_number=? "
                "AND status='pending'",
                (now, asset["campaign_id"], asset["calendar_version_id"], asset["post_number"]),
            )
            connection.execute(
                """
                INSERT INTO design_review_links (
                    id,creative_asset_id,campaign_id,calendar_version_id,post_number,
                    asset_hash,token_hash,status,expires_at,opened_at,decided_at,
                    revoked_at,created_at
                ) VALUES (?,?,?,?,?,?,?,'pending',?,NULL,NULL,NULL,?)
                """,
                (
                    link_id, clean_asset_id, asset["campaign_id"], asset["calendar_version_id"],
                    asset["post_number"], asset["file_sha256"], clean_token_hash,
                    clean_expires, now,
                ),
            )
            self._insert_event(
                connection,
                campaign_id=asset["campaign_id"],
                event_type="design_review_link_created",
                details={
                    "design_review_link_id": link_id,
                    "creative_asset_id": clean_asset_id,
                    "calendar_version_id": asset["calendar_version_id"],
                    "post_number": asset["post_number"],
                    "asset_version": asset["asset_version"],
                    "expires_at": clean_expires,
                },
                from_status=campaign["status"],
                to_status=campaign["status"],
                timestamp=now,
            )
            row = connection.execute(
                "SELECT * FROM design_review_links WHERE id=?", (link_id,)
            ).fetchone()
            connection.commit()
        return _design_review_link_from_row(row)

    def get_design_review_link_bundle(
        self, token_hash: str, *, mark_opened: bool = False
    ) -> dict[str, Any]:
        """Resolve a still-active design-review capability to immutable review material."""

        clean_hash = _sha256_hash(token_hash, "token_hash")
        now = _utc_now()
        with self._connection() as connection:
            if mark_opened:
                connection.execute("BEGIN IMMEDIATE")
            link = connection.execute(
                "SELECT * FROM design_review_links WHERE token_hash=?", (clean_hash,)
            ).fetchone()
            if link is None:
                raise RecordNotFound("Design review link was not found.")
            if link["status"] != "pending":
                raise StoreConflict("This design review link is no longer active.")
            if link["expires_at"] <= now:
                raise StoreConflict("This design review link has expired.")
            asset = connection.execute(
                "SELECT * FROM creative_assets WHERE id=?", (link["creative_asset_id"],)
            ).fetchone()
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (link["campaign_id"],)
            ).fetchone()
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (link["calendar_version_id"], link["campaign_id"]),
            ).fetchone()
            if asset is None or campaign is None or calendar is None:
                raise StoreConflict("This design review link is unavailable.")
            if campaign["status"] not in {"fully_approved", "approved"}:
                raise InvalidStatusTransition(
                    "This campaign no longer has final Senior content approval."
                )
            latest_calendar = connection.execute(
                "SELECT id FROM calendar_versions WHERE campaign_id=? ORDER BY version DESC LIMIT 1",
                (link["campaign_id"],),
            ).fetchone()
            if latest_calendar is None or latest_calendar["id"] != link["calendar_version_id"]:
                raise StoreConflict("This design review link is for an older content version.")
            latest_asset = connection.execute(
                "SELECT id FROM creative_assets WHERE campaign_id=? AND calendar_version_id=? "
                "AND post_number=? ORDER BY asset_version DESC LIMIT 1",
                (link["campaign_id"], link["calendar_version_id"], link["post_number"]),
            ).fetchone()
            if latest_asset is None or latest_asset["id"] != asset["id"]:
                raise StoreConflict("A newer creative version has replaced this review link.")
            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if (
                calculated_hash != calendar["content_hash"]
                or asset["content_hash"] != calculated_hash
                or link["asset_hash"] != asset["file_sha256"]
            ):
                raise StoreConflict("This design review link does not match the approved source.")
            if connection.execute(
                "SELECT 1 FROM design_approvals WHERE creative_asset_id=?", (asset["id"],)
            ).fetchone() is not None:
                raise StoreConflict("This creative version already has a Senior design decision.")
            design_brief = connection.execute(
                "SELECT * FROM design_briefs WHERE id=?", (asset["design_brief_id"],)
            ).fetchone()
            client = connection.execute(
                "SELECT * FROM clients WHERE id=?", (campaign["client_id"],)
            ).fetchone()
            if design_brief is None or client is None:
                raise StoreConflict("Design review source material is unavailable.")
            if mark_opened and link["opened_at"] is None:
                connection.execute(
                    "UPDATE design_review_links SET opened_at=? WHERE id=?", (now, link["id"])
                )
                link = connection.execute(
                    "SELECT * FROM design_review_links WHERE id=?", (link["id"],)
                ).fetchone()
                connection.commit()
        return {
            "link": _design_review_link_from_row(link),
            "asset": _creative_asset_from_row(asset),
            "campaign": _campaign_from_row(campaign),
            "calendar": _calendar_from_row(calendar),
            "client": _client_from_row(client),
            "design_brief": _design_brief_from_row(design_brief),
        }

    def decide_design_review_link(
        self,
        token_hash: str,
        decision: str,
        approver_name: str,
        approver_email: str,
        feedback: str = "",
        *,
        change_fields: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Consume a design-review link without mutating the approved content package."""

        clean_hash = _sha256_hash(token_hash, "token_hash")
        clean_decision = _approval_choice(decision, "decision", {"approved", "rejected"})
        clean_name = _required_text(approver_name, "approver_name", max_length=200)
        clean_email = _required_text(approver_email, "approver_email", max_length=320)
        clean_feedback = _bounded_optional_text(feedback, "feedback", max_length=5000)
        allowed_fields = (
            "Layout", "Image / Visual", "Colors", "Typography", "Text Placement",
            "Logo / Branding", "CTA Placement", "Carousel Slides", "Reel Scenes / B-roll",
            "Thumbnail", "Other",
        )
        raw_fields = [] if change_fields is None else list(change_fields)
        requested = {str(value).strip() for value in raw_fields if str(value).strip()}
        unknown = requested.difference(allowed_fields)
        if unknown:
            raise ValueError("Unsupported design change field(s): " + ", ".join(sorted(unknown)))
        clean_fields = [field for field in allowed_fields if field in requested]
        if clean_decision == "rejected":
            if not clean_feedback:
                raise ValueError("feedback is required when a design is rejected.")
            if not clean_fields:
                raise ValueError("Select at least one design field that needs changes.")
        elif clean_fields:
            raise ValueError("change_fields are allowed only when requesting design changes.")
        now = _utc_now()
        approval_id = str(uuid4())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            link = connection.execute(
                "SELECT * FROM design_review_links WHERE token_hash=?", (clean_hash,)
            ).fetchone()
            if link is None:
                raise RecordNotFound("Design review link was not found.")
            if link["status"] != "pending" or link["expires_at"] <= now:
                raise StoreConflict("This design review link is no longer active.")
            asset = connection.execute(
                "SELECT * FROM creative_assets WHERE id=?", (link["creative_asset_id"],)
            ).fetchone()
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (link["campaign_id"],)
            ).fetchone()
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (link["calendar_version_id"], link["campaign_id"]),
            ).fetchone()
            if asset is None or campaign is None or calendar is None:
                raise StoreConflict("This design review link is unavailable.")
            if campaign["status"] not in {"fully_approved", "approved"}:
                raise InvalidStatusTransition("Final Senior content approval is required.")
            latest_asset = connection.execute(
                "SELECT id FROM creative_assets WHERE campaign_id=? AND calendar_version_id=? "
                "AND post_number=? ORDER BY asset_version DESC LIMIT 1",
                (link["campaign_id"], link["calendar_version_id"], link["post_number"]),
            ).fetchone()
            if latest_asset is None or latest_asset["id"] != asset["id"]:
                raise StoreConflict("A newer creative version has replaced this review link.")
            latest_calendar = connection.execute(
                "SELECT id FROM calendar_versions WHERE campaign_id=? ORDER BY version DESC LIMIT 1",
                (link["campaign_id"],),
            ).fetchone()
            if latest_calendar is None or latest_calendar["id"] != link["calendar_version_id"]:
                raise StoreConflict("This design review link is for an older content version.")
            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if calculated_hash != calendar["content_hash"] or asset["content_hash"] != calculated_hash:
                raise StoreConflict("The creative no longer matches the approved content version.")
            design_brief = connection.execute(
                "SELECT content_hash FROM design_briefs WHERE id=?", (asset["design_brief_id"],)
            ).fetchone()
            if design_brief is None or design_brief["content_hash"] != calculated_hash:
                raise StoreConflict("The creative no longer matches its approved Design Brief.")
            if link["asset_hash"] != asset["file_sha256"]:
                raise StoreConflict("The design review link does not match the creative file.")
            try:
                connection.execute(
                    """
                    INSERT INTO design_approvals (
                        id,creative_asset_id,campaign_id,calendar_version_id,post_number,
                        decision,approver_name,approver_email,feedback,change_fields_json,
                        asset_hash,decided_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        approval_id, asset["id"], link["campaign_id"], link["calendar_version_id"],
                        link["post_number"], clean_decision, clean_name, clean_email,
                        clean_feedback, _serialize_json(clean_fields, "change_fields"),
                        asset["file_sha256"], now,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise StoreConflict("This creative version already has a Senior design decision.") from error
            connection.execute(
                "UPDATE design_review_links SET status='decided',decided_at=? WHERE id=?",
                (now, link["id"]),
            )
            connection.execute(
                "UPDATE design_review_links SET status='revoked',revoked_at=? "
                "WHERE creative_asset_id=? AND id<>? AND status='pending'",
                (now, asset["id"], link["id"]),
            )
            self._insert_event(
                connection,
                campaign_id=link["campaign_id"],
                event_type="design_approval_recorded",
                details={
                    "design_approval_id": approval_id,
                    "creative_asset_id": asset["id"],
                    "calendar_version_id": link["calendar_version_id"],
                    "post_number": link["post_number"],
                    "asset_version": asset["asset_version"],
                    "decision": clean_decision,
                    "change_fields": clean_fields,
                    "asset_hash": asset["file_sha256"],
                },
                from_status=campaign["status"],
                to_status=campaign["status"],
                timestamp=now,
            )
            approval = connection.execute(
                "SELECT * FROM design_approvals WHERE id=?", (approval_id,)
            ).fetchone()
            updated_link = connection.execute(
                "SELECT * FROM design_review_links WHERE id=?", (link["id"],)
            ).fetchone()
            connection.commit()
        return {
            "approval": _design_approval_from_row(approval),
            "asset": _creative_asset_from_row(asset),
            "link": _design_review_link_from_row(updated_link),
        }


    def save_brand_kit(self, client_id: str, brand_kit: Mapping[str, Any]) -> dict[str, Any]:
        """Append one immutable Brand Kit version for a client.

        Saving an unchanged normalized kit is idempotent and returns the current
        latest version instead of creating duplicate history.
        """
        from brand_kit import normalize_brand_kit

        clean_client_id = _canonical_uuid(client_id, "client_id")
        normalized = normalize_brand_kit(brand_kit)
        serialized = _serialize_json(normalized, "brand_kit")
        now = _utc_now()
        record_id = str(uuid4())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            client = connection.execute(
                "SELECT id FROM clients WHERE id=?", (clean_client_id,)
            ).fetchone()
            if client is None:
                raise RecordNotFound(f"Client {clean_client_id} was not found.")
            latest = connection.execute(
                "SELECT * FROM client_brand_kits WHERE client_id=? "
                "ORDER BY version DESC LIMIT 1",
                (clean_client_id,),
            ).fetchone()
            if latest is not None and latest["kit_json"] == serialized:
                connection.commit()
                return {
                    "id": latest["id"],
                    "client_id": latest["client_id"],
                    "version": latest["version"],
                    "kit": _deserialize_json(latest["kit_json"]),
                    "created_at": latest["created_at"],
                }
            next_version = 1 if latest is None else int(latest["version"]) + 1
            connection.execute(
                "INSERT INTO client_brand_kits (id,client_id,version,kit_json,created_at) "
                "VALUES (?,?,?,?,?)",
                (record_id, clean_client_id, next_version, serialized, now),
            )
            row = connection.execute(
                "SELECT * FROM client_brand_kits WHERE id=?", (record_id,)
            ).fetchone()
            connection.commit()
        return {
            "id": row["id"],
            "client_id": row["client_id"],
            "version": row["version"],
            "kit": _deserialize_json(row["kit_json"]),
            "created_at": row["created_at"],
        }

    def get_latest_brand_kit(self, client_id: str) -> dict[str, Any] | None:
        clean_client_id = _canonical_uuid(client_id, "client_id")
        with self._connection() as connection:
            client = connection.execute(
                "SELECT id FROM clients WHERE id=?", (clean_client_id,)
            ).fetchone()
            if client is None:
                raise RecordNotFound(f"Client {clean_client_id} was not found.")
            row = connection.execute(
                "SELECT * FROM client_brand_kits WHERE client_id=? "
                "ORDER BY version DESC LIMIT 1",
                (clean_client_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "client_id": row["client_id"],
            "version": row["version"],
            "kit": _deserialize_json(row["kit_json"]),
            "created_at": row["created_at"],
        }

    def list_brand_kits(self, client_id: str) -> list[dict[str, Any]]:
        clean_client_id = _canonical_uuid(client_id, "client_id")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM client_brand_kits WHERE client_id=? "
                "ORDER BY version DESC",
                (clean_client_id,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "client_id": row["client_id"],
                "version": row["version"],
                "kit": _deserialize_json(row["kit_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # Manual client-share audit APIs appear before the automated review APIs.
    def upsert_review_recipient(
        self,
        campaign_id: str,
        role: str,
        display_name: str,
        phone_e164: str,
        consent_at: str,
        *,
        recipient_id: str | None = None,
    ) -> dict[str, Any]:
        """Configure one consented WhatsApp reviewer for a campaign role."""

        cid = _canonical_uuid(campaign_id, "campaign_id")
        clean_role = _approval_choice(role, "role", {"senior", "client"})
        name = _required_text(
            display_name, "display_name", max_length=MAX_RECIPIENT_NAME_CHARS
        )
        phone = _e164_phone(phone_e164)
        consent = _utc_timestamp(consent_at, "consent_at")
        requested_id = (
            _canonical_uuid(recipient_id, "recipient_id") if recipient_id else None
        )
        now = _utc_now()

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not _row_exists(connection, "campaigns", cid):
                raise RecordNotFound(f"Campaign {cid} was not found.")
            existing = connection.execute(
                "SELECT * FROM review_recipients WHERE campaign_id=? AND role=?",
                (cid, clean_role),
            ).fetchone()
            if existing is not None:
                if requested_id and requested_id != existing["id"]:
                    raise StoreConflict(
                        f"The {clean_role} recipient already has a different ID."
                    )
                changed = (name, phone, consent) != (
                    existing["display_name"],
                    existing["phone_e164"],
                    existing["consent_at"],
                )
                active = connection.execute(
                    """
                    SELECT 1 FROM review_requests
                    WHERE recipient_id=? AND status IN ('pending','opened')
                      AND expires_at>? LIMIT 1
                    """,
                    (existing["id"], now),
                ).fetchone()
                if changed and active is not None:
                    raise StoreConflict(
                        "Revoke the active request before changing that recipient."
                    )
                if changed:
                    connection.execute(
                        """
                        UPDATE review_recipients
                        SET display_name=?, phone_e164=?, consent_at=?, updated_at=?
                        WHERE id=?
                        """,
                        (name, phone, consent, now, existing["id"]),
                    )
                resolved_id = existing["id"]
            else:
                resolved_id = requested_id or str(uuid4())
                try:
                    connection.execute(
                        """
                        INSERT INTO review_recipients (
                            id, campaign_id, role, display_name, phone_e164,
                            consent_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (resolved_id, cid, clean_role, name, phone, consent, now, now),
                    )
                except sqlite3.IntegrityError as error:
                    raise StoreConflict(
                        "The recipient ID or campaign role is already configured."
                    ) from error
            self._insert_event(
                connection,
                campaign_id=cid,
                event_type="review_recipient_configured",
                details={"recipient_id": resolved_id, "role": clean_role},
                from_status=None,
                to_status=None,
                timestamp=now,
            )
            row = connection.execute(
                "SELECT * FROM review_recipients WHERE id=?", (resolved_id,)
            ).fetchone()
            connection.commit()
        return _review_recipient_from_row(row)

    def list_review_recipients(self, campaign_id: str) -> list[dict[str, Any]]:
        cid = _canonical_uuid(campaign_id, "campaign_id")
        with self._connection() as connection:
            if not _row_exists(connection, "campaigns", cid):
                raise RecordNotFound(f"Campaign {cid} was not found.")
            rows = connection.execute(
                "SELECT * FROM review_recipients WHERE campaign_id=? ORDER BY role DESC",
                (cid,),
            ).fetchall()
        return [_review_recipient_from_row(row) for row in rows]

    def create_review_request(
        self,
        campaign_id: str,
        calendar_version_id: str,
        role: str,
        recipient_id: str,
        token_hash: str,
        expires_at: str,
        *,
        review_request_id: str | None = None,
        outbox_dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a stage-bound request and optional identifier-only outbox row."""

        spec = {
            "campaign_id": _canonical_uuid(campaign_id, "campaign_id"),
            "calendar_version_id": _canonical_uuid(
                calendar_version_id, "calendar_version_id"
            ),
            "role": _approval_choice(role, "role", {"senior", "client"}),
            "recipient_id": _canonical_uuid(recipient_id, "recipient_id"),
            "token_hash": _sha256_hash(token_hash, "token_hash"),
            "expires_at": _future_utc_timestamp(expires_at, "expires_at"),
            "review_request_id": (
                _canonical_uuid(review_request_id, "review_request_id")
                if review_request_id else str(uuid4())
            ),
            "outbox_dedupe_key": (
                _dedupe_key(outbox_dedupe_key)
                if outbox_dedupe_key is not None else None
            ),
        }
        now = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            request_id, outbox_id = self._insert_review_request_locked(
                connection, spec, now
            )
            connection.commit()
        return {
            "review_request": self.get_review_request(request_id),
            "outbox": (
                self._get_notification_outbox(outbox_id) if outbox_id else None
            ),
        }

    def get_review_request(self, review_request_id: str) -> dict[str, Any]:
        request_id = _canonical_uuid(review_request_id, "review_request_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM review_requests WHERE id=?", (request_id,)
            ).fetchone()
        if row is None:
            raise RecordNotFound(f"Review request {request_id} was not found.")
        return _review_request_from_row(row)

    def get_review_request_by_token_hash(self, token_hash: str) -> dict[str, Any]:
        clean_hash = _sha256_hash(token_hash, "token_hash")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM review_requests WHERE token_hash=?", (clean_hash,)
            ).fetchone()
        if row is None:
            raise RecordNotFound("Review request was not found.")
        return _review_request_from_row(row)

    def list_review_requests(
        self,
        campaign_id: str,
        role: str | None = None,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return bounded newest-first request metadata without credential hashes."""

        cid = _canonical_uuid(campaign_id, "campaign_id")
        clean_role = (
            _approval_choice(role, "role", {"senior", "client"})
            if role is not None else None
        )
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise TypeError("limit must be an integer.")
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        with self._connection() as connection:
            if not _row_exists(connection, "campaigns", cid):
                raise RecordNotFound(f"Campaign {cid} was not found.")
            if clean_role is None:
                rows = connection.execute(
                    "SELECT * FROM review_requests WHERE campaign_id=? "
                    "ORDER BY created_at DESC,rowid DESC LIMIT ?",
                    (cid, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM review_requests WHERE campaign_id=? AND role=? "
                    "ORDER BY created_at DESC,rowid DESC LIMIT ?",
                    (cid, clean_role, limit),
                ).fetchall()
        return [_review_request_from_row(row) for row in rows]

    def get_review_request_notification_bundle(
        self, review_request_id: str
    ) -> dict[str, Any]:
        """Return the separately authorized PII context needed by a sender."""

        request_id = _canonical_uuid(review_request_id, "review_request_id")
        now = _utc_now()
        with self._connection() as connection:
            request = connection.execute(
                "SELECT * FROM review_requests WHERE id=?", (request_id,)
            ).fetchone()
            if request is None:
                raise RecordNotFound(f"Review request {request_id} was not found.")
            if request["status"] != "pending" or request["expires_at"] <= now:
                raise StoreConflict("That review request is not available for delivery.")
            campaign, calendar, recipient, _ = self._load_review_context_locked(
                connection, request, now
            )
        return {
            "campaign": _campaign_from_row(campaign),
            "latest_calendar": _calendar_from_row(calendar),
            "review_request": _review_request_from_row(request),
            "recipient": _review_recipient_from_row(recipient),
        }

    def get_notification_outbox(self, outbox_id: str) -> dict[str, Any]:
        clean_id = _canonical_uuid(outbox_id, "outbox_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM notification_outbox WHERE id=?", (clean_id,)
            ).fetchone()
        if row is None:
            raise RecordNotFound(f"Outbox item {clean_id} was not found.")
        return _notification_outbox_from_row(row)

    _get_notification_outbox = get_notification_outbox

    def revoke_review_request(self, review_request_id: str) -> dict[str, Any]:
        request_id = _canonical_uuid(review_request_id, "review_request_id")
        now = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM review_requests WHERE id=?", (request_id,)
            ).fetchone()
            if row is None:
                raise RecordNotFound(f"Review request {request_id} was not found.")
            if row["status"] == "decided":
                raise StoreConflict("A decided review request cannot be revoked.")
            if row["status"] != "revoked":
                connection.execute(
                    "UPDATE review_requests SET status='revoked',revoked_at=? WHERE id=?",
                    (now, request_id),
                )
                connection.execute(
                    "UPDATE review_sessions SET consumed_at=COALESCE(consumed_at,?) "
                    "WHERE review_request_id=?",
                    (now, request_id),
                )
                connection.execute(
                    "UPDATE notification_outbox SET status='cancelled',updated_at=? "
                    "WHERE review_request_id=? AND status IN ('pending','processing')",
                    (now, request_id),
                )
                self._insert_event(
                    connection, campaign_id=row["campaign_id"],
                    event_type="review_request_revoked",
                    details={"review_request_id": request_id, "role": row["role"]},
                    from_status=None, to_status=None, timestamp=now,
                )
            result = connection.execute(
                "SELECT * FROM review_requests WHERE id=?", (request_id,)
            ).fetchone()
            connection.commit()
        return _review_request_from_row(result)

    def open_review_session(
        self,
        token_hash: str,
        session_hash: str,
        expires_at: str,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Consume a one-use link token and create a short-lived review session."""

        clean_token_hash = _sha256_hash(token_hash, "token_hash")
        clean_session_hash = _sha256_hash(session_hash, "session_hash")
        clean_expires_at = _future_utc_timestamp(expires_at, "expires_at")
        clean_session_id = (
            _canonical_uuid(session_id, "session_id") if session_id else str(uuid4())
        )
        now = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            request = connection.execute(
                "SELECT * FROM review_requests WHERE token_hash=?",
                (clean_token_hash,),
            ).fetchone()
            if request is None:
                raise RecordNotFound("Review request was not found.")
            if request["status"] != "pending":
                raise StoreConflict("This review link has already been used or revoked.")
            if request["expires_at"] <= now:
                raise StoreConflict("This review link has expired.")
            if clean_expires_at > request["expires_at"]:
                raise ValueError("Session expiry cannot exceed review-link expiry.")
            self._load_review_context_locked(connection, request, now)
            try:
                connection.execute(
                    """
                    INSERT INTO review_sessions (
                        id, review_request_id, session_hash, expires_at,
                        consumed_at, created_at
                    ) VALUES (?, ?, ?, ?, NULL, ?)
                    """,
                    (clean_session_id, request["id"], clean_session_hash,
                     clean_expires_at, now),
                )
                connection.execute(
                    "UPDATE review_requests SET status='opened',opened_at=? WHERE id=?",
                    (now, request["id"]),
                )
            except sqlite3.IntegrityError as error:
                raise StoreConflict("That review session is already in use.") from error
            self._insert_event(
                connection, campaign_id=request["campaign_id"],
                event_type="review_link_opened",
                details={
                    "review_request_id": request["id"],
                    "review_session_id": clean_session_id,
                    "role": request["role"],
                },
                from_status=None, to_status=None, timestamp=now,
            )
            request_row = connection.execute(
                "SELECT * FROM review_requests WHERE id=?", (request["id"],)
            ).fetchone()
            session_row = connection.execute(
                "SELECT * FROM review_sessions WHERE id=?", (clean_session_id,)
            ).fetchone()
            connection.commit()
        return {
            "review_request": _review_request_from_row(request_row),
            "review_session": _review_session_from_row(session_row),
        }

    def get_review_session_bundle(self, session_hash: str) -> dict[str, Any]:
        """Read a still-valid session's exact immutable review material."""

        clean_hash = _sha256_hash(session_hash, "session_hash")
        now = _utc_now()
        with self._connection() as connection:
            session = connection.execute(
                "SELECT * FROM review_sessions WHERE session_hash=?", (clean_hash,)
            ).fetchone()
            if session is None:
                raise RecordNotFound("Review session was not found.")
            if session["consumed_at"] is not None:
                raise StoreConflict("This review session has already been consumed.")
            if session["expires_at"] <= now:
                raise StoreConflict("This review session has expired.")
            request = connection.execute(
                "SELECT * FROM review_requests WHERE id=?",
                (session["review_request_id"],),
            ).fetchone()
            if request["status"] != "opened" or request["expires_at"] <= now:
                raise StoreConflict("This review request is no longer active.")
            campaign, calendar, recipient, _ = self._load_review_context_locked(
                connection, request, now
            )
            approvals = connection.execute(
                "SELECT * FROM approvals WHERE campaign_id=? "
                "ORDER BY decided_at,rowid",
                (request["campaign_id"],),
            ).fetchall()
        return {
            "campaign": _campaign_from_row(campaign),
            "latest_calendar": _calendar_from_row(calendar),
            "review_request": _review_request_from_row(request),
            "review_session": _review_session_from_row(session),
            "recipient": _review_recipient_from_row(recipient),
            "approvals": [_approval_from_row(row) for row in approvals],
        }

    def decide_review_session(
        self,
        session_hash: str,
        decision: str,
        feedback: str = "",
        *,
        next_review_request: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Consume a session and record a WhatsApp-identified decision atomically.

        A senior approval may include a precomputed client request specification;
        that request and its optional outbox marker commit with the approval.
        """

        clean_session_hash = _sha256_hash(session_hash, "session_hash")
        clean_decision = _approval_choice(
            decision, "decision", {"approved", "rejected"}
        )
        clean_feedback = _bounded_optional_text(
            feedback, "feedback", max_length=MAX_APPROVAL_FEEDBACK_CHARS
        )
        if clean_decision == "rejected" and not clean_feedback:
            raise ValueError("feedback is required when a review is rejected.")
        next_spec = _next_review_request_spec(next_review_request)
        if next_spec is not None and clean_decision != "approved":
            raise ValueError("A client request can only follow a senior approval.")
        now = _utc_now()
        approval_id = str(uuid4())
        next_request_id: str | None = None
        outbox_id: str | None = None

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            session = connection.execute(
                "SELECT * FROM review_sessions WHERE session_hash=?",
                (clean_session_hash,),
            ).fetchone()
            if session is None:
                raise RecordNotFound("Review session was not found.")
            if session["consumed_at"] is not None:
                raise StoreConflict("This review session has already been consumed.")
            if session["expires_at"] <= now:
                raise StoreConflict("This review session has expired.")
            request = connection.execute(
                "SELECT * FROM review_requests WHERE id=?",
                (session["review_request_id"],),
            ).fetchone()
            if request["status"] != "opened":
                raise StoreConflict("This review request is no longer open.")
            if request["expires_at"] <= now:
                raise StoreConflict("This review request has expired.")
            campaign, calendar, recipient, content_hash = (
                self._load_review_context_locked(connection, request, now)
            )
            role = request["role"]
            if next_spec is not None and role != "senior":
                raise ValueError(
                    "Only a senior approval can create the next client request."
                )
            old_status = campaign["status"]
            new_status = (
                "pending_client_review"
                if role == "senior" and clean_decision == "approved"
                else "fully_approved"
                if role == "client" and clean_decision == "approved"
                else "revision_required"
            )
            try:
                connection.execute(
                    """
                    INSERT INTO approvals (
                        id, campaign_id, calendar_version_id, role, decision,
                        approver_name, approver_email, approver_phone_e164,
                        identity_channel, review_request_id, feedback,
                        content_hash, decided_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?,
                              'whatsapp_link', ?, ?, ?, ?)
                    """,
                    (approval_id, request["campaign_id"], request["calendar_version_id"],
                     role, clean_decision, recipient["display_name"],
                     recipient["phone_e164"], request["id"], clean_feedback,
                     content_hash, now),
                )
            except sqlite3.IntegrityError as error:
                raise StoreConflict(
                    f"The {role} decision for this version already exists."
                ) from error
            connection.execute(
                "UPDATE campaigns SET status=?,updated_at=? WHERE id=?",
                (new_status, now, request["campaign_id"]),
            )
            connection.execute(
                "UPDATE review_requests SET status='decided',decided_at=? WHERE id=?",
                (now, request["id"]),
            )
            connection.execute(
                "UPDATE review_sessions SET consumed_at=? WHERE id=?",
                (now, session["id"]),
            )
            connection.execute(
                "UPDATE notification_outbox SET status='cancelled',updated_at=? "
                "WHERE review_request_id=? AND status IN ('pending','processing')",
                (now, request["id"]),
            )
            self._insert_event(
                connection, campaign_id=request["campaign_id"],
                event_type="approval_recorded",
                details={
                    "approval_id": approval_id,
                    "calendar_version_id": request["calendar_version_id"],
                    "review_request_id": request["id"],
                    "role": role, "decision": clean_decision,
                    "content_hash": content_hash,
                },
                from_status=old_status, to_status=new_status, timestamp=now,
            )
            if next_spec is not None:
                linked_spec = dict(next_spec)
                linked_spec.update({
                    "campaign_id": request["campaign_id"],
                    "calendar_version_id": request["calendar_version_id"],
                    "role": "client",
                })
                next_request_id, outbox_id = self._insert_review_request_locked(
                    connection, linked_spec, now
                )
            approval_row = connection.execute(
                "SELECT * FROM approvals WHERE id=?", (approval_id,)
            ).fetchone()
            campaign_row = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (request["campaign_id"],)
            ).fetchone()
            next_row = (
                connection.execute(
                    "SELECT * FROM review_requests WHERE id=?", (next_request_id,)
                ).fetchone()
                if next_request_id else None
            )
            outbox_row = (
                connection.execute(
                    "SELECT * FROM notification_outbox WHERE id=?", (outbox_id,)
                ).fetchone()
                if outbox_id else None
            )
            connection.commit()
        return {
            "approval": _approval_from_row(approval_row),
            "campaign": _campaign_from_row(campaign_row),
            "next_review_request": (
                _review_request_from_row(next_row) if next_row else None
            ),
            "outbox": _notification_outbox_from_row(outbox_row) if outbox_row else None,
        }

    def create_senior_review_link(
        self,
        campaign_id: str,
        calendar_version_id: str,
        token_hash: str,
        expires_at: str,
    ) -> dict[str, Any]:
        """Create one revocable, version-bound Senior share link.

        Only a SHA-256 hash of the opaque capability token is stored. Creating a
        new link revokes any still-pending link for the same calendar version.
        """

        clean_campaign_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_version_id = _canonical_uuid(calendar_version_id, "calendar_version_id")
        clean_hash = _sha256_hash(token_hash, "token_hash")
        clean_expires_at = _future_utc_timestamp(expires_at, "expires_at")
        now = _utc_now()
        link_id = str(uuid4())

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (clean_campaign_id,)
            ).fetchone()
            if campaign is None:
                raise RecordNotFound(f"Campaign {clean_campaign_id} was not found.")
            if campaign["status"] not in {"pending_senior_review", "pending_review"}:
                raise InvalidStatusTransition(
                    "A Senior review link can only be created while Senior review is pending."
                )
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (clean_version_id, clean_campaign_id),
            ).fetchone()
            if calendar is None:
                raise RecordNotFound(
                    "That calendar version does not belong to this campaign."
                )
            latest = connection.execute(
                "SELECT id FROM calendar_versions WHERE campaign_id=? "
                "ORDER BY version DESC LIMIT 1",
                (clean_campaign_id,),
            ).fetchone()
            if latest is None or latest["id"] != clean_version_id:
                raise StoreConflict(
                    "Only the latest calendar version can receive a Senior review link."
                )

            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if calculated_hash != calendar["content_hash"]:
                raise StoreConflict(
                    "The calendar content no longer matches its stored hash."
                )
            duplicate_approval = connection.execute(
                "SELECT 1 FROM approvals WHERE campaign_id=? AND calendar_version_id=? "
                "AND role='senior'",
                (clean_campaign_id, clean_version_id),
            ).fetchone()
            if duplicate_approval is not None:
                raise StoreConflict(
                    "This calendar version already has a Senior decision."
                )

            connection.execute(
                "UPDATE senior_review_links SET status='revoked',revoked_at=? "
                "WHERE campaign_id=? AND calendar_version_id=? AND status='pending'",
                (now, clean_campaign_id, clean_version_id),
            )
            try:
                connection.execute(
                    """
                    INSERT INTO senior_review_links (
                        id,campaign_id,calendar_version_id,content_hash,token_hash,
                        status,expires_at,opened_at,decided_at,revoked_at,created_at
                    ) VALUES (?,?,?,?,?,'pending',?,NULL,NULL,NULL,?)
                    """,
                    (
                        link_id, clean_campaign_id, clean_version_id,
                        calculated_hash, clean_hash, clean_expires_at, now,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise StoreConflict("Could not create a unique Senior review link.") from error
            self._insert_event(
                connection,
                campaign_id=clean_campaign_id,
                event_type="senior_review_link_created",
                details={
                    "review_link_id": link_id,
                    "calendar_version_id": clean_version_id,
                    "expires_at": clean_expires_at,
                },
                from_status=campaign["status"],
                to_status=campaign["status"],
                timestamp=now,
            )
            row = connection.execute(
                "SELECT * FROM senior_review_links WHERE id=?", (link_id,)
            ).fetchone()
            connection.commit()
        return _senior_review_link_from_row(row)

    def get_senior_review_link_bundle(
        self, token_hash: str, *, mark_opened: bool = False
    ) -> dict[str, Any]:
        """Resolve a pending Senior review capability without exposing its hash."""

        clean_hash = _sha256_hash(token_hash, "token_hash")
        now = _utc_now()
        with self._connection() as connection:
            if mark_opened:
                connection.execute("BEGIN IMMEDIATE")
            link = connection.execute(
                "SELECT * FROM senior_review_links WHERE token_hash=?", (clean_hash,)
            ).fetchone()
            if link is None:
                raise RecordNotFound("Senior review link was not found.")
            if link["status"] != "pending":
                raise StoreConflict("This Senior review link is no longer active.")
            if link["expires_at"] <= now:
                raise StoreConflict("This Senior review link has expired.")

            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (link["campaign_id"],)
            ).fetchone()
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (link["calendar_version_id"], link["campaign_id"]),
            ).fetchone()
            if campaign is None or calendar is None:
                raise StoreConflict("This Senior review link is unavailable.")
            if campaign["status"] not in {"pending_senior_review", "pending_review"}:
                raise StoreConflict("This campaign is no longer awaiting Senior review.")
            latest = connection.execute(
                "SELECT id FROM calendar_versions WHERE campaign_id=? "
                "ORDER BY version DESC LIMIT 1",
                (link["campaign_id"],),
            ).fetchone()
            if latest is None or latest["id"] != link["calendar_version_id"]:
                raise StoreConflict("This Senior review link is for an older version.")
            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if calculated_hash != calendar["content_hash"] or calculated_hash != link["content_hash"]:
                raise StoreConflict("This Senior review link does not match the saved calendar.")
            client = connection.execute(
                "SELECT * FROM clients WHERE id=?", (campaign["client_id"],)
            ).fetchone()
            if client is None:
                raise StoreConflict("The client record for this review is unavailable.")
            if mark_opened and link["opened_at"] is None:
                connection.execute(
                    "UPDATE senior_review_links SET opened_at=? WHERE id=?",
                    (now, link["id"]),
                )
                link = connection.execute(
                    "SELECT * FROM senior_review_links WHERE id=?", (link["id"],)
                ).fetchone()
                connection.commit()
            return {
                "link": _senior_review_link_from_row(link),
                "campaign": _campaign_from_row(campaign),
                "calendar": _calendar_from_row(calendar),
                "client": _client_from_row(client),
            }

    def get_senior_change_request(
        self, campaign_id: str, calendar_version_id: str
    ) -> dict[str, Any] | None:
        """Return the structured Senior change request for one calendar version."""

        clean_campaign_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_calendar_id = _canonical_uuid(calendar_version_id, "calendar_version_id")
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM senior_change_requests "
                "WHERE campaign_id=? AND calendar_version_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (clean_campaign_id, clean_calendar_id),
            ).fetchone()
        return _senior_change_request_from_row(row) if row is not None else None

    def decide_senior_review_link(
        self,
        token_hash: str,
        decision: str,
        approver_name: str,
        approver_email: str,
        feedback: str = "",
        *,
        change_request: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Save a Senior link decision and consume the capability atomically.

        Rejections may include a structured field-level change request. The plain
        ``feedback`` value remains on the immutable approval record for backward
        compatibility and human-readable audit history.
        """

        clean_hash = _sha256_hash(token_hash, "token_hash")
        clean_decision = _approval_choice(
            decision, "decision", {"approved", "rejected"}
        )
        clean_name = _required_text(
            approver_name, "approver_name", max_length=MAX_APPROVER_NAME_CHARS
        )
        clean_email = _required_text(
            approver_email, "approver_email", max_length=MAX_APPROVER_EMAIL_CHARS
        )
        clean_feedback = _bounded_optional_text(
            feedback, "feedback", max_length=MAX_APPROVAL_FEEDBACK_CHARS
        )
        if clean_decision == "rejected" and not clean_feedback:
            raise ValueError("Required changes description is mandatory when requesting changes.")

        normalized_change: dict[str, Any] | None = None
        if clean_decision == "rejected" and change_request is not None:
            normalized_change = _normalize_senior_change_request(
                change_request, required_changes=clean_feedback
            )

        now = _utc_now()
        approval_id = str(uuid4())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            link = connection.execute(
                "SELECT * FROM senior_review_links WHERE token_hash=?", (clean_hash,)
            ).fetchone()
            if link is None:
                raise RecordNotFound("Senior review link was not found.")
            if link["status"] != "pending":
                raise StoreConflict("This Senior review link is no longer active.")
            if link["expires_at"] <= now:
                raise StoreConflict("This Senior review link has expired.")
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (link["campaign_id"],)
            ).fetchone()
            calendar = connection.execute(
                "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
                (link["calendar_version_id"], link["campaign_id"]),
            ).fetchone()
            if campaign is None or calendar is None:
                raise StoreConflict("This Senior review link is unavailable.")
            if campaign["status"] not in {"pending_senior_review", "pending_review"}:
                raise InvalidStatusTransition(
                    "This campaign is no longer awaiting Senior review."
                )
            latest = connection.execute(
                "SELECT id FROM calendar_versions WHERE campaign_id=? "
                "ORDER BY version DESC LIMIT 1",
                (link["campaign_id"],),
            ).fetchone()
            if latest is None or latest["id"] != link["calendar_version_id"]:
                raise StoreConflict("This Senior review link is for an older version.")
            calculated_hash = _calendar_content_hash(
                _deserialize_json(calendar["headers_json"]),
                _deserialize_json(calendar["rows_json"]),
                _deserialize_json(calendar["client_metadata_json"]),
                _deserialize_json(calendar["generation_metadata_json"]),
            )
            if calculated_hash != calendar["content_hash"] or calculated_hash != link["content_hash"]:
                raise StoreConflict("This Senior review link does not match the saved calendar.")
            duplicate = connection.execute(
                "SELECT 1 FROM approvals WHERE campaign_id=? AND calendar_version_id=? "
                "AND role='senior'",
                (link["campaign_id"], link["calendar_version_id"]),
            ).fetchone()
            if duplicate is not None:
                raise StoreConflict("This calendar version already has a Senior decision.")

            if normalized_change is not None:
                headers = list(
                    require_supported_calendar_headers(
                        _deserialize_json(calendar["headers_json"])
                    )
                )
                rows = _deserialize_json(calendar["rows_json"])
                unavailable_fields = [
                    field
                    for field in normalized_change["fields"]
                    if field not in headers
                ]
                if unavailable_fields:
                    raise ValueError(
                        "This calendar version does not contain: "
                        + ", ".join(unavailable_fields)
                        + "."
                    )
                expected_columns = len(headers)
                content_rows = [
                    (index, row) for index, row in enumerate(rows)
                    if isinstance(row, list) and len(row) == expected_columns
                ]
                format_index = headers.index("Format")
                if normalized_change["scope"] in {
                    "specific_post", "specific_posts"
                }:
                    selected_rows: list[Any] = []
                    for target in normalized_change["posts"]:
                        post_number = target["post_number"]
                        if post_number > len(content_rows):
                            raise ValueError(
                                "A selected post is outside this calendar version."
                            )
                        expected_row_index, selected_row = content_rows[
                            post_number - 1
                        ]
                        if target["row_index"] != expected_row_index:
                            raise ValueError(
                                "A selected post no longer matches this calendar version."
                            )
                        selected_rows.append(selected_row)
                    if (
                        "Reel Script" in normalized_change["fields"]
                        and not any(
                            str(row[format_index]).strip().casefold()
                            in REEL_SCRIPT_FORMATS
                            for row in selected_rows
                        )
                    ):
                        raise ValueError(
                            "None of the selected posts has a Reel Script to change."
                        )
                elif "Reel Script" in normalized_change["fields"] and not any(
                    str(row[format_index]).strip().casefold() in REEL_SCRIPT_FORMATS
                    for _, row in content_rows
                ):
                    raise ValueError(
                        "This calendar has no Reel or Video posts with a Reel Script to change."
                    )

            new_status = "fully_approved" if clean_decision == "approved" else "revision_required"
            try:
                connection.execute(
                    """
                    INSERT INTO approvals (
                        id,campaign_id,calendar_version_id,role,decision,
                        approver_name,approver_email,approver_phone_e164,
                        identity_channel,review_request_id,feedback,content_hash,decided_at
                    ) VALUES (?,?,?,'senior',?,?,?,NULL,
                              'local_self_reported',NULL,?,?,?)
                    """,
                    (
                        approval_id, link["campaign_id"], link["calendar_version_id"],
                        clean_decision, clean_name, clean_email, clean_feedback,
                        calculated_hash, now,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise StoreConflict(
                    "This calendar version already has a Senior decision."
                ) from error

            change_request_row = None
            if normalized_change is not None:
                change_request_id = str(uuid4())
                connection.execute(
                    """
                    INSERT INTO senior_change_requests (
                        id,campaign_id,calendar_version_id,approval_id,scope,
                        post_number,row_index,posts_json,fields_json,
                        required_changes,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        change_request_id,
                        link["campaign_id"],
                        link["calendar_version_id"],
                        approval_id,
                        normalized_change["scope"],
                        normalized_change["post_number"],
                        normalized_change["row_index"],
                        _serialize_json(normalized_change["posts"], "posts"),
                        _serialize_json(normalized_change["fields"], "fields"),
                        clean_feedback,
                        now,
                    ),
                )
                change_request_row = connection.execute(
                    "SELECT * FROM senior_change_requests WHERE id=?",
                    (change_request_id,),
                ).fetchone()

            connection.execute(
                "UPDATE campaigns SET status=?,updated_at=? WHERE id=?",
                (new_status, now, link["campaign_id"]),
            )
            connection.execute(
                "UPDATE senior_review_links SET status='decided',decided_at=? WHERE id=?",
                (now, link["id"]),
            )
            connection.execute(
                "UPDATE senior_review_links SET status='revoked',revoked_at=? "
                "WHERE campaign_id=? AND calendar_version_id=? AND id<>? "
                "AND status='pending'",
                (now, link["campaign_id"], link["calendar_version_id"], link["id"]),
            )
            event_details = {
                "approval_id": approval_id,
                "calendar_version_id": link["calendar_version_id"],
                "role": "senior",
                "decision": clean_decision,
                "content_hash": calculated_hash,
                "review_link_id": link["id"],
            }
            if change_request_row is not None:
                event_details.update(
                    {
                        "change_request_id": change_request_row["id"],
                        "change_scope": change_request_row["scope"],
                        "change_fields": _deserialize_json(change_request_row["fields_json"]),
                        "post_number": change_request_row["post_number"],
                        "post_numbers": [
                            target["post_number"]
                            for target in _deserialize_json(
                                change_request_row["posts_json"]
                            )
                        ],
                    }
                )
            self._insert_event(
                connection,
                campaign_id=link["campaign_id"],
                event_type="approval_recorded",
                details=event_details,
                from_status=campaign["status"],
                to_status=new_status,
                timestamp=now,
            )
            approval = connection.execute(
                "SELECT * FROM approvals WHERE id=?", (approval_id,)
            ).fetchone()
            updated_campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (link["campaign_id"],)
            ).fetchone()
            updated_link = connection.execute(
                "SELECT * FROM senior_review_links WHERE id=?", (link["id"],)
            ).fetchone()
            connection.commit()
        return {
            "approval": _approval_from_row(approval),
            "campaign": _campaign_from_row(updated_campaign),
            "link": _senior_review_link_from_row(updated_link),
            "change_request": (
                _senior_change_request_from_row(change_request_row)
                if change_request_row is not None else None
            ),
        }

    def list_notification_outbox(
        self, *, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """List identifier-only notification jobs without recipient PII."""

        clean_status = (
            _approval_choice(
                status, "status",
                {"pending", "processing", "sent", "failed", "cancelled"},
            )
            if status is not None else None
        )
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise TypeError("limit must be an integer.")
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        with self._connection() as connection:
            if clean_status is None:
                rows = connection.execute(
                    "SELECT * FROM notification_outbox ORDER BY created_at,rowid LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM notification_outbox WHERE status=? "
                    "ORDER BY created_at,rowid LIMIT ?",
                    (clean_status, limit),
                ).fetchall()
        return [_notification_outbox_from_row(row) for row in rows]

    def claim_notification_outbox(
        self, *, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Atomically claim due jobs and increment their delivery attempts."""

        if not isinstance(limit, int) or isinstance(limit, bool):
            raise TypeError("limit must be an integer.")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100.")
        now = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            ids = [
                row["id"] for row in connection.execute(
                    """
                    SELECT id FROM notification_outbox
                    WHERE status='pending' AND available_at<=?
                    ORDER BY available_at,created_at,rowid LIMIT ?
                    """,
                    (now, limit),
                ).fetchall()
            ]
            for outbox_id in ids:
                connection.execute(
                    """
                    UPDATE notification_outbox
                    SET status='processing',attempt_count=attempt_count+1,
                        claimed_at=?,updated_at=?
                    WHERE id=? AND status='pending'
                    """,
                    (now, now, outbox_id),
                )
            rows = [
                connection.execute(
                    "SELECT * FROM notification_outbox WHERE id=?", (item,)
                ).fetchone()
                for item in ids
            ]
            connection.commit()
        return [_notification_outbox_from_row(row) for row in rows]

    def mark_notification_outbox(
        self,
        outbox_id: str,
        status: str,
        *,
        provider_message_id: str | None = None,
        error_code: str | None = None,
        retry_at: str | None = None,
    ) -> dict[str, Any]:
        """Complete, fail, or reschedule one claimed notification job."""

        clean_id = _canonical_uuid(outbox_id, "outbox_id")
        clean_status = _approval_choice(
            status, "status", {"sent", "failed", "pending"}
        )
        provider_id = (
            _required_text(
                provider_message_id, "provider_message_id",
                max_length=MAX_PROVIDER_ID_CHARS,
            )
            if provider_message_id is not None else None
        )
        clean_error = (
            _required_text(error_code, "error_code", max_length=MAX_ERROR_CODE_CHARS)
            if error_code is not None else None
        )
        if clean_status == "pending":
            if retry_at is None:
                raise ValueError("retry_at is required when rescheduling a job.")
            available_at = _future_utc_timestamp(retry_at, "retry_at")
        else:
            if retry_at is not None:
                raise ValueError("retry_at is only allowed for pending retries.")
            available_at = None
        now = _utc_now()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM notification_outbox WHERE id=?", (clean_id,)
            ).fetchone()
            if row is None:
                raise RecordNotFound(f"Outbox item {clean_id} was not found.")
            if row["status"] != "processing":
                raise StoreConflict("Only a claimed notification can be marked.")
            connection.execute(
                """
                UPDATE notification_outbox
                SET status=?, provider_message_id=?,
                    available_at=COALESCE(?,available_at),
                    claimed_at=CASE WHEN ?='pending' THEN NULL ELSE claimed_at END,
                    sent_at=CASE WHEN ?='sent' THEN ? ELSE NULL END,
                    last_error_code=?, updated_at=?
                WHERE id=?
                """,
                (clean_status, provider_id, available_at, clean_status,
                 clean_status, now, clean_error, now, clean_id),
            )
            result = connection.execute(
                "SELECT * FROM notification_outbox WHERE id=?", (clean_id,)
            ).fetchone()
            connection.commit()
        return _notification_outbox_from_row(result)

    def transition_campaign_status(
        self,
        campaign_id: str,
        new_status: str,
        *,
        event_type: str = "status_changed",
        details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Apply and audit one valid lifecycle transition atomically."""

        clean_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_status = _validate_status(new_status)
        clean_event_type = _required_text(event_type, "event_type", max_length=120)
        details_value = _require_mapping(details, "details")
        # Serialize before opening a write transaction so invalid values cannot
        # leave the connection in an open transaction.
        _serialize_json(details_value, "details")
        timestamp = _utc_now()

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status FROM campaigns WHERE id = ?", (clean_id,)
            ).fetchone()
            if row is None:
                raise RecordNotFound(f"Campaign {clean_id} was not found.")
            old_status = row["status"]
            if clean_status == old_status:
                connection.rollback()
                return self.get_campaign(clean_id)
            if clean_status not in ALLOWED_STATUS_TRANSITIONS[old_status]:
                raise InvalidStatusTransition(
                    f"Campaign cannot transition from {old_status} to {clean_status}."
                )
            connection.execute(
                "UPDATE campaigns SET status = ?, updated_at = ? WHERE id = ?",
                (clean_status, timestamp, clean_id),
            )
            self._insert_event(
                connection,
                campaign_id=clean_id,
                event_type=clean_event_type,
                details=details_value,
                from_status=old_status,
                to_status=clean_status,
                timestamp=timestamp,
            )
            connection.commit()

        return self.get_campaign(clean_id)

    def append_event(
        self,
        campaign_id: str,
        event_type: str,
        details: Mapping[str, Any] | None = None,
        *,
        from_status: str | None = None,
        to_status: str | None = None,
    ) -> dict[str, Any]:
        """Append metadata about workflow progress without changing campaign state."""

        clean_id = _canonical_uuid(campaign_id, "campaign_id")
        clean_event_type = _required_text(event_type, "event_type", max_length=120)
        details_value = _require_mapping(details, "details")
        clean_from = _validate_optional_status(from_status, "from_status")
        clean_to = _validate_optional_status(to_status, "to_status")
        timestamp = _utc_now()

        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not _row_exists(connection, "campaigns", clean_id):
                raise RecordNotFound(f"Campaign {clean_id} was not found.")
            event_id = self._insert_event(
                connection,
                campaign_id=clean_id,
                event_type=clean_event_type,
                details=details_value,
                from_status=clean_from,
                to_status=clean_to,
                timestamp=timestamp,
            )
            connection.commit()
        return self._get_event(event_id)

    def list_events(
        self, campaign_id: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        clean_id = _canonical_uuid(campaign_id, "campaign_id")
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise TypeError("limit must be an integer.")
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        with self._connection() as connection:
            if not _row_exists(connection, "campaigns", clean_id):
                raise RecordNotFound(f"Campaign {clean_id} was not found.")
            rows = connection.execute(
                """
                SELECT * FROM workflow_events
                WHERE campaign_id = ?
                ORDER BY created_at ASC, rowid ASC
                LIMIT ?
                """,
                (clean_id, limit),
            ).fetchall()
        return [_event_from_row(row) for row in rows]

    def _insert_review_request_locked(
        self, connection: sqlite3.Connection, spec: Mapping[str, Any], now: str,
    ) -> tuple[str, str | None]:
        campaign, _calendar, _recipient, content_hash = (
            self._load_review_context_for_fields_locked(
                connection, spec["campaign_id"], spec["calendar_version_id"],
                spec["role"], spec["recipient_id"], None, now,
            )
        )
        if spec["expires_at"] <= now:
            raise ValueError("expires_at must be in the future.")
        expired = connection.execute(
            """
            SELECT id FROM review_requests
            WHERE campaign_id=? AND calendar_version_id=? AND role=?
              AND status IN ('pending','opened') AND expires_at<=?
            """,
            (spec["campaign_id"], spec["calendar_version_id"], spec["role"], now),
        ).fetchall()
        for row in expired:
            connection.execute(
                "UPDATE review_requests SET status='revoked',revoked_at=? WHERE id=?",
                (now, row["id"]),
            )
            connection.execute(
                "UPDATE review_sessions SET consumed_at=COALESCE(consumed_at,?) "
                "WHERE review_request_id=?", (now, row["id"]),
            )
            connection.execute(
                "UPDATE notification_outbox SET status='cancelled',updated_at=? "
                "WHERE review_request_id=? AND status IN ('pending','processing')",
                (now, row["id"]),
            )
        active = connection.execute(
            """
            SELECT 1 FROM review_requests
            WHERE campaign_id=? AND calendar_version_id=? AND role=?
              AND status IN ('pending','opened') LIMIT 1
            """,
            (spec["campaign_id"], spec["calendar_version_id"], spec["role"]),
        ).fetchone()
        if active is not None:
            raise StoreConflict("An active request already exists for that review stage.")
        try:
            connection.execute(
                """
                INSERT INTO review_requests (
                    id,campaign_id,calendar_version_id,content_hash,role,
                    recipient_id,token_hash,status,expires_at,opened_at,
                    decided_at,revoked_at,created_at
                ) VALUES (?,?,?,?,?,?,?,'pending',?,NULL,NULL,NULL,?)
                """,
                (spec["review_request_id"], spec["campaign_id"],
                 spec["calendar_version_id"], content_hash, spec["role"],
                 spec["recipient_id"], spec["token_hash"], spec["expires_at"], now),
            )
        except sqlite3.IntegrityError as error:
            raise StoreConflict("The review request ID or token hash is already in use.") from error
        self._insert_event(
            connection, campaign_id=campaign["id"],
            event_type="review_request_created",
            details={
                "review_request_id": spec["review_request_id"],
                "calendar_version_id": spec["calendar_version_id"],
                "recipient_id": spec["recipient_id"], "role": spec["role"],
                "content_hash": content_hash,
            },
            from_status=None, to_status=None, timestamp=now,
        )
        outbox_id = None
        if spec.get("outbox_dedupe_key") is not None:
            outbox_id = str(uuid4())
            try:
                connection.execute(
                    """
                    INSERT INTO notification_outbox (
                        id,review_request_id,dedupe_key,status,attempt_count,
                        provider_message_id,available_at,claimed_at,sent_at,
                        last_error_code,created_at,updated_at
                    ) VALUES (?,?,?,'pending',0,NULL,?,NULL,NULL,NULL,?,?)
                    """,
                    (outbox_id, spec["review_request_id"],
                     spec["outbox_dedupe_key"], now, now, now),
                )
            except sqlite3.IntegrityError as error:
                raise StoreConflict("The notification dedupe key is already in use.") from error
        return spec["review_request_id"], outbox_id

    def _load_review_context_locked(
        self, connection: sqlite3.Connection, request: Mapping[str, Any], now: str,
    ) -> tuple[sqlite3.Row, sqlite3.Row, sqlite3.Row, str]:
        return self._load_review_context_for_fields_locked(
            connection,
            request["campaign_id"], request["calendar_version_id"],
            request["role"], request["recipient_id"], request["content_hash"], now,
        )

    def _load_review_context_for_fields_locked(
        self,
        connection: sqlite3.Connection,
        campaign_id: str,
        calendar_version_id: str,
        role: str,
        recipient_id: str,
        expected_hash: str | None,
        now: str,
    ) -> tuple[sqlite3.Row, sqlite3.Row, sqlite3.Row, str]:
        campaign = connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (campaign_id,)
        ).fetchone()
        if campaign is None:
            raise RecordNotFound(f"Campaign {campaign_id} was not found.")
        calendar = connection.execute(
            "SELECT * FROM calendar_versions WHERE id=? AND campaign_id=?",
            (calendar_version_id, campaign_id),
        ).fetchone()
        if calendar is None:
            raise RecordNotFound("That calendar version does not belong to the campaign.")
        latest = connection.execute(
            "SELECT id FROM calendar_versions WHERE campaign_id=? "
            "ORDER BY version DESC LIMIT 1", (campaign_id,),
        ).fetchone()
        if latest is None or latest["id"] != calendar_version_id:
            raise StoreConflict("Only the latest calendar version can be reviewed.")
        calculated_hash = _calendar_content_hash(
            _deserialize_json(calendar["headers_json"]),
            _deserialize_json(calendar["rows_json"]),
            _deserialize_json(calendar["client_metadata_json"]),
            _deserialize_json(calendar["generation_metadata_json"]),
        )
        if calculated_hash != calendar["content_hash"]:
            raise StoreConflict("The calendar content no longer matches its stored hash.")
        if expected_hash is not None and expected_hash != calculated_hash:
            raise StoreConflict("The review request does not match the calendar hash.")
        recipient = connection.execute(
            "SELECT * FROM review_recipients WHERE id=? AND campaign_id=? AND role=?",
            (recipient_id, campaign_id, role),
        ).fetchone()
        if recipient is None:
            raise StoreConflict("The review recipient does not match campaign and role.")
        status = campaign["status"]
        if role == "senior":
            if status not in {"pending_senior_review", "pending_review"}:
                raise InvalidStatusTransition(
                    "A senior link is only valid during senior review."
                )
        elif status != "pending_client_review":
            raise InvalidStatusTransition(
                "A client link requires prior senior approval."
            )
        else:
            senior = connection.execute(
                """
                SELECT content_hash FROM approvals
                WHERE campaign_id=? AND calendar_version_id=?
                  AND role='senior' AND decision='approved'
                """,
                (campaign_id, calendar_version_id),
            ).fetchone()
            if senior is None or senior["content_hash"] != calculated_hash:
                raise InvalidStatusTransition(
                    "Client review requires a hash-matched senior approval."
                )
        return campaign, calendar, recipient, calculated_hash

    def _get_calendar_version(self, version_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM calendar_versions WHERE id = ?", (version_id,)
            ).fetchone()
        if row is None:  # Defensive; this method follows a successful insert.
            raise RecordNotFound(f"Calendar version {version_id} was not found.")
        return _calendar_from_row(row)

    def _get_event(self, event_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM workflow_events WHERE id = ?", (event_id,)
            ).fetchone()
        if row is None:  # Defensive; this method follows a successful insert.
            raise RecordNotFound(f"Workflow event {event_id} was not found.")
        return _event_from_row(row)

    def _get_approval(self, approval_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
        if row is None:  # Defensive; this method follows a successful insert.
            raise RecordNotFound(f"Approval {approval_id} was not found.")
        return _approval_from_row(row)

    def _insert_event(
        self,
        connection: sqlite3.Connection,
        *,
        campaign_id: str,
        event_type: str,
        details: Mapping[str, Any],
        from_status: str | None,
        to_status: str | None,
        timestamp: str,
    ) -> str:
        _reject_sensitive_event_details(details)
        event_id = str(uuid4())
        connection.execute(
            """
            INSERT INTO workflow_events (
                id, campaign_id, event_type, from_status, to_status,
                details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                campaign_id,
                event_type,
                from_status,
                to_status,
                _serialize_json(details, "details"),
                timestamp,
            ),
        )
        return event_id

    def _initialize_schema(self) -> None:
        with self._connection() as connection:
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise CampaignStoreError(
                    f"Database schema version {version} is newer than supported "
                    f"version {SCHEMA_VERSION}."
                )
            connection.execute("PRAGMA journal_mode = WAL")
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            core_tables = {"clients", "campaigns", "calendar_versions", "workflow_events"}
            if not tables.intersection(core_tables):
                self._create_v2_schema(connection)
            elif not core_tables.issubset(tables):
                missing = ", ".join(sorted(core_tables - tables))
                raise CampaignStoreError(
                    f"Database schema is incomplete; missing table(s): {missing}."
                )
            elif not self._has_v2_core_schema(connection):
                # Also repairs the short-lived partial-v2 state where user_version
                # was advanced before the v2 tables/columns had been installed.
                self._rebuild_core_as_v2(connection)

            self._ensure_v2_auxiliary_schema(connection)
            self._ensure_v3_review_schema(connection)
            self._ensure_v5_senior_share_schema(connection)
            self._ensure_v6_senior_change_schema(connection)
            self._ensure_v7_design_brief_schema(connection)
            self._ensure_v8_creative_review_schema(connection)
            self._ensure_v9_brand_kit_schema(connection)
            self._ensure_v10_creative_provenance_schema(connection)
            self._ensure_v11_professional_workflow_schema(connection)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.commit()

            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise CampaignStoreError(
                    "Database migration failed its foreign-key integrity check."
                )

    @staticmethod
    def _create_v2_schema(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE clients (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                normalized_name TEXT NOT NULL UNIQUE,
                metadata_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        CampaignStore._create_campaigns_v2_table(connection, "campaigns")
        CampaignStore._create_calendar_versions_v2_table(
            connection, "calendar_versions"
        )
        connection.execute(
            """
            CREATE TABLE workflow_events (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                from_status TEXT,
                to_status TEXT,
                details_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
            )
            """
        )

    @staticmethod
    def _create_campaigns_v2_table(
        connection: sqlite3.Connection, table_name: str
    ) -> None:
        if table_name not in {
            "campaigns", "campaigns_v2_migration", "campaigns_v11_migration"
        }:
            raise ValueError("Unsupported internal campaign table name.")
        connection.execute(
            f"""
            CREATE TABLE {table_name} (
                id TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                external_id TEXT,
                request_id TEXT UNIQUE,
                status TEXT NOT NULL CHECK (
                    status IN (
                        'generating', 'generation_unknown',
                        'marketing_draft',
                        'pending_senior_review', 'pending_client_review',
                        'revision_required', 'fully_approved',
                        'pending_review', 'approved', 'rejected',
                        'generation_failed'
                    )
                ),
                intake_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE RESTRICT
            )
            """
        )

    @staticmethod
    def _create_calendar_versions_v2_table(
        connection: sqlite3.Connection, table_name: str
    ) -> None:
        if table_name not in {"calendar_versions", "calendar_versions_v2_migration"}:
            raise ValueError("Unsupported internal calendar table name.")
        connection.execute(
            f"""
            CREATE TABLE {table_name} (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version > 0),
                headers_json TEXT NOT NULL,
                rows_json TEXT NOT NULL,
                client_metadata_json TEXT NOT NULL,
                generation_metadata_json TEXT NOT NULL,
                content_hash TEXT NOT NULL CHECK (
                    length(content_hash) = 64
                    AND content_hash NOT GLOB '*[^0-9a-f]*'
                ),
                created_at TEXT NOT NULL,
                UNIQUE (campaign_id, version),
                UNIQUE (campaign_id, id),
                FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
            )
            """
        )

    @staticmethod
    def _has_v2_core_schema(connection: sqlite3.Connection) -> bool:
        calendar_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(calendar_versions)"
            ).fetchall()
        }
        campaign_sql_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'campaigns'"
        ).fetchone()
        campaign_sql = (campaign_sql_row[0] or "").lower() if campaign_sql_row else ""
        return "content_hash" in calendar_columns and all(
            status in campaign_sql
            for status in (
                "pending_senior_review",
                "pending_client_review",
                "revision_required",
                "fully_approved",
            )
        )

    def _rebuild_core_as_v2(self, connection: sqlite3.Connection) -> None:
        connection.commit()
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DROP TABLE IF EXISTS campaigns_v2_migration")
            connection.execute("DROP TABLE IF EXISTS calendar_versions_v2_migration")
            self._create_campaigns_v2_table(connection, "campaigns_v2_migration")
            self._create_calendar_versions_v2_table(
                connection, "calendar_versions_v2_migration"
            )
            connection.execute(
                """
                INSERT INTO campaigns_v2_migration (
                    id, client_id, external_id, request_id, status,
                    intake_json, created_at, updated_at
                )
                SELECT id, client_id, external_id, request_id, status,
                       intake_json, created_at, updated_at
                FROM campaigns
                """
            )
            versions = connection.execute(
                """
                SELECT id, campaign_id, version, headers_json, rows_json,
                       client_metadata_json, generation_metadata_json, created_at
                FROM calendar_versions
                ORDER BY campaign_id, version
                """
            ).fetchall()
            for row in versions:
                content_hash = _calendar_content_hash(
                    _deserialize_json(row["headers_json"]),
                    _deserialize_json(row["rows_json"]),
                    _deserialize_json(row["client_metadata_json"]),
                    _deserialize_json(row["generation_metadata_json"]),
                )
                connection.execute(
                    """
                    INSERT INTO calendar_versions_v2_migration (
                        id, campaign_id, version, headers_json, rows_json,
                        client_metadata_json, generation_metadata_json,
                        content_hash, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["id"],
                        row["campaign_id"],
                        row["version"],
                        row["headers_json"],
                        row["rows_json"],
                        row["client_metadata_json"],
                        row["generation_metadata_json"],
                        content_hash,
                        row["created_at"],
                    ),
                )
            connection.execute("DROP TABLE calendar_versions")
            connection.execute("DROP TABLE campaigns")
            connection.execute(
                "ALTER TABLE campaigns_v2_migration RENAME TO campaigns"
            )
            connection.execute(
                "ALTER TABLE calendar_versions_v2_migration "
                "RENAME TO calendar_versions"
            )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.execute("PRAGMA foreign_keys = ON")

    @staticmethod
    def _ensure_v2_auxiliary_schema(connection: sqlite3.Connection) -> None:
        approvals_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'approvals'"
        ).fetchone()
        expected_approval_columns = {
            "id",
            "campaign_id",
            "calendar_version_id",
            "role",
            "decision",
            "approver_name",
            "approver_email",
            "feedback",
            "content_hash",
            "decided_at",
        }
        if approvals_exists:
            actual_columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(approvals)").fetchall()
            }
            if not expected_approval_columns.issubset(actual_columns):
                raise CampaignStoreError(
                    "The approvals table exists but does not match schema v2."
                )
        elif connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='approvals_v2_archive'"
        ).fetchone() is not None:
            CampaignStore._create_approvals_v3_table(connection)
            connection.execute(
                """
                INSERT OR IGNORE INTO approvals (
                    id,campaign_id,calendar_version_id,role,decision,
                    approver_name,approver_email,approver_phone_e164,
                    identity_channel,review_request_id,feedback,content_hash,decided_at
                )
                SELECT id,campaign_id,calendar_version_id,role,decision,
                       approver_name,approver_email,NULL,
                       'local_self_reported',NULL,feedback,content_hash,decided_at
                FROM approvals_v2_archive
                """
            )
        else:
            connection.execute(
                """
                CREATE TABLE approvals (
                    id TEXT PRIMARY KEY,
                    campaign_id TEXT NOT NULL,
                    calendar_version_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('senior', 'client')),
                    decision TEXT NOT NULL CHECK (
                        decision IN ('approved', 'rejected')
                    ),
                    approver_name TEXT NOT NULL CHECK (
                        length(approver_name) BETWEEN 1 AND 200
                    ),
                    approver_email TEXT NOT NULL CHECK (
                        length(approver_email) BETWEEN 1 AND 320
                    ),
                    feedback TEXT NOT NULL DEFAULT '' CHECK (
                        length(feedback) <= 5000
                    ),
                    content_hash TEXT NOT NULL CHECK (
                        length(content_hash) = 64
                        AND content_hash NOT GLOB '*[^0-9a-f]*'
                    ),
                    decided_at TEXT NOT NULL,
                    UNIQUE (campaign_id, calendar_version_id, role),
                    FOREIGN KEY (campaign_id, calendar_version_id)
                        REFERENCES calendar_versions(campaign_id, id)
                        ON DELETE RESTRICT
                )
                """
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS campaigns_client_idx "
            "ON campaigns(client_id, created_at DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS campaigns_external_idx "
            "ON campaigns(external_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS calendar_versions_campaign_idx "
            "ON calendar_versions(campaign_id, version DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS workflow_events_campaign_idx "
            "ON workflow_events(campaign_id, created_at, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS approvals_campaign_idx "
            "ON approvals(campaign_id, decided_at, id)"
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS approvals_no_update
            BEFORE UPDATE ON approvals
            BEGIN
                SELECT RAISE(ABORT, 'approval decisions are immutable');
            END
            """
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS approvals_no_delete
            BEFORE DELETE ON approvals
            BEGIN
                SELECT RAISE(ABORT, 'approval decisions are append-only');
            END
            """
        )

    @staticmethod
    def _ensure_v3_review_schema(connection: sqlite3.Connection) -> None:
        """Install review-link tables and rebuild v2 approvals without data loss."""

        table_sql = {
            "review_recipients": """
                CREATE TABLE review_recipients (
                    id TEXT PRIMARY KEY,
                    campaign_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('senior','client')),
                    display_name TEXT NOT NULL CHECK (length(display_name) BETWEEN 1 AND 200),
                    phone_e164 TEXT NOT NULL CHECK (
                        length(phone_e164) BETWEEN 9 AND 16
                        AND substr(phone_e164,1,1)='+'
                        AND substr(phone_e164,2,1) BETWEEN '1' AND '9'
                        AND substr(phone_e164,2) NOT GLOB '*[^0-9]*'
                    ),
                    consent_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (campaign_id, role),
                    UNIQUE (id, campaign_id, role),
                    FOREIGN KEY (campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                )
            """,
            "review_requests": """
                CREATE TABLE review_requests (
                    id TEXT PRIMARY KEY,
                    campaign_id TEXT NOT NULL,
                    calendar_version_id TEXT NOT NULL,
                    content_hash TEXT NOT NULL CHECK (
                        length(content_hash)=64 AND content_hash NOT GLOB '*[^0-9a-f]*'
                    ),
                    role TEXT NOT NULL CHECK (role IN ('senior','client')),
                    recipient_id TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE CHECK (
                        length(token_hash)=64 AND token_hash NOT GLOB '*[^0-9a-f]*'
                    ),
                    status TEXT NOT NULL CHECK (status IN ('pending','opened','decided','revoked')),
                    expires_at TEXT NOT NULL,
                    opened_at TEXT,
                    decided_at TEXT,
                    revoked_at TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (campaign_id, calendar_version_id)
                        REFERENCES calendar_versions(campaign_id, id) ON DELETE RESTRICT,
                    FOREIGN KEY (recipient_id, campaign_id, role)
                        REFERENCES review_recipients(id, campaign_id, role) ON DELETE RESTRICT
                )
            """,
            "review_sessions": """
                CREATE TABLE review_sessions (
                    id TEXT PRIMARY KEY,
                    review_request_id TEXT NOT NULL UNIQUE,
                    session_hash TEXT NOT NULL UNIQUE CHECK (
                        length(session_hash)=64 AND session_hash NOT GLOB '*[^0-9a-f]*'
                    ),
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (review_request_id) REFERENCES review_requests(id) ON DELETE RESTRICT
                )
            """,
            "notification_outbox": """
                CREATE TABLE notification_outbox (
                    id TEXT PRIMARY KEY,
                    review_request_id TEXT NOT NULL UNIQUE,
                    dedupe_key TEXT NOT NULL UNIQUE CHECK (length(dedupe_key) BETWEEN 1 AND 300),
                    status TEXT NOT NULL CHECK (status IN ('pending','processing','sent','failed','cancelled')),
                    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
                    provider_message_id TEXT,
                    available_at TEXT NOT NULL,
                    claimed_at TEXT,
                    sent_at TEXT,
                    last_error_code TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (review_request_id) REFERENCES review_requests(id) ON DELETE RESTRICT
                )
            """,
        }
        expected = {
            "review_recipients": {"id","campaign_id","role","display_name","phone_e164","consent_at","created_at","updated_at"},
            "review_requests": {"id","campaign_id","calendar_version_id","content_hash","role","recipient_id","token_hash","status","expires_at","opened_at","decided_at","revoked_at","created_at"},
            "review_sessions": {"id","review_request_id","session_hash","expires_at","consumed_at","created_at"},
            "notification_outbox": {"id","review_request_id","dedupe_key","status","attempt_count","provider_message_id","available_at","claimed_at","sent_at","last_error_code","created_at","updated_at"},
        }
        for table, sql in table_sql.items():
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if exists is None:
                connection.execute(sql)
            else:
                columns = {
                    row[1] for row in connection.execute(
                        f"PRAGMA table_info({table})"
                    ).fetchall()
                }
                if not expected[table].issubset(columns):
                    raise CampaignStoreError(
                        f"The {table} table does not match schema v3."
                    )

        approval_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(approvals)")
        }
        v3_approval_columns = {
            "approver_phone_e164", "identity_channel", "review_request_id"
        }
        if not v3_approval_columns.issubset(approval_columns):
            CampaignStore._rebuild_approvals_as_v3(connection)
        CampaignStore._ensure_v3_indexes_and_triggers(connection)

    @staticmethod
    def _rebuild_approvals_as_v3(connection: sqlite3.Connection) -> None:
        """Copy v2 approvals into v3 while retaining an immutable archive table."""

        archive = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='approvals_v2_archive'"
        ).fetchone()
        if archive is not None:
            raise CampaignStoreError(
                "An approvals v2 archive already exists but migration is incomplete."
            )
        connection.execute("BEGIN IMMEDIATE")
        try:
            old_count = connection.execute(
                "SELECT COUNT(*) FROM approvals"
            ).fetchone()[0]
            connection.execute(
                "ALTER TABLE approvals RENAME TO approvals_v2_archive"
            )
            CampaignStore._create_approvals_v3_table(connection)
            connection.execute(
                """
                INSERT INTO approvals (
                    id,campaign_id,calendar_version_id,role,decision,
                    approver_name,approver_email,approver_phone_e164,
                    identity_channel,review_request_id,feedback,content_hash,decided_at
                )
                SELECT id,campaign_id,calendar_version_id,role,decision,
                       approver_name,approver_email,NULL,
                       'local_self_reported',NULL,feedback,content_hash,decided_at
                FROM approvals_v2_archive
                """
            )
            new_count = connection.execute(
                "SELECT COUNT(*) FROM approvals"
            ).fetchone()[0]
            if new_count != old_count:
                raise CampaignStoreError(
                    "Approval migration row-count verification failed."
                )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise

    @staticmethod
    def _create_approvals_v3_table(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE approvals (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                calendar_version_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('senior','client')),
                decision TEXT NOT NULL CHECK (decision IN ('approved','rejected')),
                approver_name TEXT NOT NULL CHECK (length(approver_name) BETWEEN 1 AND 200),
                approver_email TEXT CHECK (
                    approver_email IS NULL OR length(approver_email) BETWEEN 1 AND 320
                ),
                approver_phone_e164 TEXT CHECK (
                    approver_phone_e164 IS NULL OR (
                        length(approver_phone_e164) BETWEEN 9 AND 16
                        AND substr(approver_phone_e164,1,1)='+'
                        AND substr(approver_phone_e164,2,1) BETWEEN '1' AND '9'
                        AND substr(approver_phone_e164,2) NOT GLOB '*[^0-9]*'
                    )
                ),
                identity_channel TEXT NOT NULL CHECK (
                    identity_channel IN ('local_self_reported','whatsapp_link')
                ),
                review_request_id TEXT UNIQUE,
                feedback TEXT NOT NULL DEFAULT '' CHECK (length(feedback) <= 5000),
                content_hash TEXT NOT NULL CHECK (
                    length(content_hash)=64 AND content_hash NOT GLOB '*[^0-9a-f]*'
                ),
                decided_at TEXT NOT NULL,
                CHECK (
                    (identity_channel='local_self_reported'
                     AND approver_email IS NOT NULL
                     AND approver_phone_e164 IS NULL
                     AND review_request_id IS NULL)
                    OR
                    (identity_channel='whatsapp_link'
                     AND approver_email IS NULL
                     AND approver_phone_e164 IS NOT NULL
                     AND review_request_id IS NOT NULL)
                ),
                UNIQUE (campaign_id, calendar_version_id, role),
                FOREIGN KEY (campaign_id, calendar_version_id)
                    REFERENCES calendar_versions(campaign_id, id) ON DELETE RESTRICT,
                FOREIGN KEY (review_request_id)
                    REFERENCES review_requests(id) ON DELETE RESTRICT
            )
            """
        )

    @staticmethod
    def _ensure_v5_senior_share_schema(connection: sqlite3.Connection) -> None:
        """Install deployment-friendly manual Senior review-link storage."""

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS senior_review_links (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                calendar_version_id TEXT NOT NULL,
                content_hash TEXT NOT NULL CHECK (
                    length(content_hash)=64 AND content_hash NOT GLOB '*[^0-9a-f]*'
                ),
                token_hash TEXT NOT NULL UNIQUE CHECK (
                    length(token_hash)=64 AND token_hash NOT GLOB '*[^0-9a-f]*'
                ),
                status TEXT NOT NULL CHECK (status IN ('pending','decided','revoked')),
                expires_at TEXT NOT NULL,
                opened_at TEXT,
                decided_at TEXT,
                revoked_at TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (campaign_id, calendar_version_id)
                    REFERENCES calendar_versions(campaign_id, id) ON DELETE RESTRICT
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS senior_review_links_campaign_idx "
            "ON senior_review_links(campaign_id,calendar_version_id,created_at)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS senior_review_links_one_active "
            "ON senior_review_links(campaign_id,calendar_version_id) "
            "WHERE status='pending'"
        )


    @staticmethod
    def _ensure_v6_senior_change_schema(connection: sqlite3.Connection) -> None:
        """Store structured Senior change requests separately from approval text."""

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS senior_change_requests (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                calendar_version_id TEXT NOT NULL,
                approval_id TEXT NOT NULL UNIQUE,
                scope TEXT NOT NULL CHECK (
                    scope IN ('specific_post','specific_posts','whole_calendar')
                ),
                post_number INTEGER,
                row_index INTEGER,
                posts_json TEXT NOT NULL,
                fields_json TEXT NOT NULL,
                required_changes TEXT NOT NULL CHECK (
                    length(required_changes) BETWEEN 1 AND 5000
                ),
                created_at TEXT NOT NULL,
                CHECK (
                    (scope='specific_post' AND post_number IS NOT NULL AND post_number > 0
                     AND row_index IS NOT NULL AND row_index >= 0)
                    OR
                    (scope='specific_posts' AND post_number IS NULL AND row_index IS NULL)
                    OR
                    (scope='whole_calendar' AND post_number IS NULL AND row_index IS NULL)
                ),
                FOREIGN KEY (campaign_id, calendar_version_id)
                    REFERENCES calendar_versions(campaign_id, id) ON DELETE RESTRICT,
                FOREIGN KEY (approval_id) REFERENCES approvals(id) ON DELETE RESTRICT
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS senior_change_requests_campaign_idx "
            "ON senior_change_requests(campaign_id,calendar_version_id,created_at)"
        )

    @staticmethod
    def _ensure_v7_design_brief_schema(connection: sqlite3.Connection) -> None:
        """Store designer-ready briefs separately from immutable approved content."""

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS design_briefs (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                calendar_version_id TEXT NOT NULL,
                content_hash TEXT NOT NULL CHECK (
                    length(content_hash)=64
                    AND content_hash NOT GLOB '*[^0-9a-f]*'
                ),
                post_number INTEGER NOT NULL CHECK (post_number > 0),
                row_index INTEGER NOT NULL CHECK (row_index >= 0),
                format TEXT NOT NULL,
                brief_version INTEGER NOT NULL CHECK (brief_version > 0),
                parent_design_brief_id TEXT,
                revision_type TEXT NOT NULL CHECK (
                    revision_type IN ('generated','manual_edit','regenerated')
                ),
                revision_note TEXT NOT NULL,
                brief_json TEXT NOT NULL,
                generation_metadata_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (
                    campaign_id, calendar_version_id, post_number, brief_version
                ),
                FOREIGN KEY (campaign_id, calendar_version_id)
                    REFERENCES calendar_versions(campaign_id, id) ON DELETE RESTRICT,
                FOREIGN KEY (parent_design_brief_id)
                    REFERENCES design_briefs(id) ON DELETE RESTRICT
            )
            """
        )
        existing_brief_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(design_briefs)"
            ).fetchall()
        }
        if "brief_version" in existing_brief_columns:
            connection.execute(
                "CREATE INDEX IF NOT EXISTS design_briefs_version_idx "
                "ON design_briefs(campaign_id,calendar_version_id,"
                "post_number,brief_version)"
            )
        else:
            connection.execute(
                "CREATE INDEX IF NOT EXISTS design_briefs_version_idx "
                "ON design_briefs(campaign_id,calendar_version_id,post_number)"
            )


    @staticmethod
    def _ensure_v8_creative_review_schema(connection: sqlite3.Connection) -> None:
        """Install immutable creative versions and separate Senior design decisions."""

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS creative_assets (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                calendar_version_id TEXT NOT NULL,
                content_hash TEXT NOT NULL CHECK (
                    length(content_hash)=64 AND content_hash NOT GLOB '*[^0-9a-f]*'
                ),
                design_brief_id TEXT NOT NULL,
                post_number INTEGER NOT NULL CHECK (post_number > 0),
                row_index INTEGER NOT NULL CHECK (row_index >= 0),
                format TEXT NOT NULL,
                asset_version INTEGER NOT NULL CHECK (asset_version > 0),
                source_type TEXT NOT NULL CHECK (source_type IN ('manual_upload','ai_generated')),
                file_name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                storage_path TEXT NOT NULL,
                file_sha256 TEXT NOT NULL CHECK (
                    length(file_sha256)=64 AND file_sha256 NOT GLOB '*[^0-9a-f]*'
                ),
                file_size INTEGER NOT NULL CHECK (file_size > 0),
                design_prompt TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (campaign_id,calendar_version_id,post_number,asset_version),
                FOREIGN KEY (campaign_id,calendar_version_id)
                    REFERENCES calendar_versions(campaign_id,id) ON DELETE RESTRICT,
                FOREIGN KEY (design_brief_id) REFERENCES design_briefs(id) ON DELETE RESTRICT
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS design_review_links (
                id TEXT PRIMARY KEY,
                creative_asset_id TEXT NOT NULL,
                campaign_id TEXT NOT NULL,
                calendar_version_id TEXT NOT NULL,
                post_number INTEGER NOT NULL CHECK (post_number > 0),
                asset_hash TEXT NOT NULL CHECK (
                    length(asset_hash)=64 AND asset_hash NOT GLOB '*[^0-9a-f]*'
                ),
                token_hash TEXT NOT NULL UNIQUE CHECK (
                    length(token_hash)=64 AND token_hash NOT GLOB '*[^0-9a-f]*'
                ),
                status TEXT NOT NULL CHECK (status IN ('pending','decided','revoked')),
                expires_at TEXT NOT NULL,
                opened_at TEXT,
                decided_at TEXT,
                revoked_at TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (creative_asset_id) REFERENCES creative_assets(id) ON DELETE RESTRICT,
                FOREIGN KEY (campaign_id,calendar_version_id)
                    REFERENCES calendar_versions(campaign_id,id) ON DELETE RESTRICT
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS design_approvals (
                id TEXT PRIMARY KEY,
                creative_asset_id TEXT NOT NULL UNIQUE,
                campaign_id TEXT NOT NULL,
                calendar_version_id TEXT NOT NULL,
                post_number INTEGER NOT NULL CHECK (post_number > 0),
                decision TEXT NOT NULL CHECK (decision IN ('approved','rejected')),
                approver_name TEXT NOT NULL CHECK (length(approver_name) BETWEEN 1 AND 200),
                approver_email TEXT NOT NULL CHECK (length(approver_email) BETWEEN 1 AND 320),
                feedback TEXT NOT NULL DEFAULT '' CHECK (length(feedback) <= 5000),
                change_fields_json TEXT NOT NULL,
                asset_hash TEXT NOT NULL CHECK (
                    length(asset_hash)=64 AND asset_hash NOT GLOB '*[^0-9a-f]*'
                ),
                decided_at TEXT NOT NULL,
                FOREIGN KEY (creative_asset_id) REFERENCES creative_assets(id) ON DELETE RESTRICT,
                FOREIGN KEY (campaign_id,calendar_version_id)
                    REFERENCES calendar_versions(campaign_id,id) ON DELETE RESTRICT
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS creative_assets_post_idx "
            "ON creative_assets(campaign_id,calendar_version_id,post_number,asset_version DESC)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS design_review_links_post_idx "
            "ON design_review_links(campaign_id,calendar_version_id,post_number,created_at)"
        )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS design_review_links_one_active "
            "ON design_review_links(campaign_id,calendar_version_id,post_number) "
            "WHERE status='pending'"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS design_approvals_campaign_idx "
            "ON design_approvals(campaign_id,calendar_version_id,post_number,decided_at)"
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS design_approvals_no_update
            BEFORE UPDATE ON design_approvals
            BEGIN
                SELECT RAISE(ABORT, 'design approval decisions are immutable');
            END
            """
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS design_approvals_no_delete
            BEFORE DELETE ON design_approvals
            BEGIN
                SELECT RAISE(ABORT, 'design approval decisions are append-only');
            END
            """
        )


    @staticmethod
    def _ensure_v9_brand_kit_schema(connection: sqlite3.Connection) -> None:
        """Install immutable, versioned client Brand Kits."""
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS client_brand_kits (
                id TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version > 0),
                kit_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (client_id, version),
                FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE RESTRICT
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS client_brand_kits_latest_idx "
            "ON client_brand_kits(client_id,version DESC)"
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS client_brand_kits_no_update
            BEFORE UPDATE ON client_brand_kits
            BEGIN
                SELECT RAISE(ABORT, 'Brand Kit versions are immutable');
            END
            """
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS client_brand_kits_no_delete
            BEFORE DELETE ON client_brand_kits
            BEGIN
                SELECT RAISE(ABORT, 'Brand Kit versions are append-only');
            END
            """
        )


    @staticmethod
    def _ensure_v10_creative_provenance_schema(connection: sqlite3.Connection) -> None:
        """Add provider/model/request metadata to immutable creative versions."""
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(creative_assets)").fetchall()
        }
        additions = (
            ("source_provider", "TEXT NOT NULL DEFAULT ''"),
            ("source_model", "TEXT NOT NULL DEFAULT ''"),
            ("source_request_id", "TEXT NOT NULL DEFAULT ''"),
            ("source_metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
        )
        for column, definition in additions:
            if column not in columns:
                connection.execute(
                    f"ALTER TABLE creative_assets ADD COLUMN {column} {definition}"
                )

    @staticmethod
    def _ensure_v11_professional_workflow_schema(
        connection: sqlite3.Connection,
    ) -> None:
        """Migrate draft states, multi-post changes, and versioned briefs."""

        campaign_sql_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='campaigns'"
        ).fetchone()
        campaign_sql = (
            (campaign_sql_row["sql"] or "").lower()
            if campaign_sql_row is not None
            else ""
        )
        change_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(senior_change_requests)"
            ).fetchall()
        }
        change_sql_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='senior_change_requests'"
        ).fetchone()
        change_sql = (
            (change_sql_row["sql"] or "").lower()
            if change_sql_row is not None
            else ""
        )
        brief_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(design_briefs)"
            ).fetchall()
        }
        migrate_campaigns = "marketing_draft" not in campaign_sql
        migrate_changes = (
            "posts_json" not in change_columns
            or "specific_posts" not in change_sql
        )
        required_brief_columns = {
            "brief_version",
            "parent_design_brief_id",
            "revision_type",
            "revision_note",
        }
        migrate_briefs = not required_brief_columns.issubset(brief_columns)

        if migrate_campaigns or migrate_changes or migrate_briefs:
            # SQLite cannot widen CHECK/UNIQUE constraints in place. Rebuild only
            # the affected tables with FK enforcement briefly disabled, then let
            # the caller's foreign_key_check validate the complete migration.
            connection.commit()
            connection.execute("PRAGMA foreign_keys = OFF")
            try:
                connection.execute("BEGIN IMMEDIATE")
                if migrate_campaigns:
                    connection.execute(
                        "DROP TABLE IF EXISTS campaigns_v11_migration"
                    )
                    CampaignStore._create_campaigns_v2_table(
                        connection, "campaigns_v11_migration"
                    )
                    connection.execute(
                        """
                        INSERT INTO campaigns_v11_migration (
                            id,client_id,external_id,request_id,status,
                            intake_json,created_at,updated_at
                        )
                        SELECT id,client_id,external_id,request_id,status,
                               intake_json,created_at,updated_at
                        FROM campaigns
                        """
                    )
                    connection.execute("DROP TABLE campaigns")
                    connection.execute(
                        "ALTER TABLE campaigns_v11_migration RENAME TO campaigns"
                    )

                if migrate_changes:
                    legacy_changes = connection.execute(
                        "SELECT * FROM senior_change_requests"
                    ).fetchall()
                    connection.execute(
                        "DROP TABLE IF EXISTS senior_change_requests_v11_migration"
                    )
                    connection.execute(
                        """
                        CREATE TABLE senior_change_requests_v11_migration (
                            id TEXT PRIMARY KEY,
                            campaign_id TEXT NOT NULL,
                            calendar_version_id TEXT NOT NULL,
                            approval_id TEXT NOT NULL UNIQUE,
                            scope TEXT NOT NULL CHECK (
                                scope IN (
                                    'specific_post','specific_posts','whole_calendar'
                                )
                            ),
                            post_number INTEGER,
                            row_index INTEGER,
                            posts_json TEXT NOT NULL,
                            fields_json TEXT NOT NULL,
                            required_changes TEXT NOT NULL CHECK (
                                length(required_changes) BETWEEN 1 AND 5000
                            ),
                            created_at TEXT NOT NULL,
                            CHECK (
                                (scope='specific_post' AND post_number IS NOT NULL
                                 AND post_number > 0 AND row_index IS NOT NULL
                                 AND row_index >= 0)
                                OR
                                (scope='specific_posts' AND post_number IS NULL
                                 AND row_index IS NULL)
                                OR
                                (scope='whole_calendar' AND post_number IS NULL
                                 AND row_index IS NULL)
                            ),
                            FOREIGN KEY (campaign_id, calendar_version_id)
                                REFERENCES calendar_versions(campaign_id, id)
                                ON DELETE RESTRICT,
                            FOREIGN KEY (approval_id) REFERENCES approvals(id)
                                ON DELETE RESTRICT
                        )
                        """
                    )
                    for legacy in legacy_changes:
                        legacy_posts = (
                            [
                                {
                                    "post_number": legacy["post_number"],
                                    "row_index": legacy["row_index"],
                                }
                            ]
                            if legacy["scope"] == "specific_post"
                            else []
                        )
                        connection.execute(
                            """
                            INSERT INTO senior_change_requests_v11_migration (
                                id,campaign_id,calendar_version_id,approval_id,
                                scope,post_number,row_index,posts_json,fields_json,
                                required_changes,created_at
                            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                            """,
                            (
                                legacy["id"],
                                legacy["campaign_id"],
                                legacy["calendar_version_id"],
                                legacy["approval_id"],
                                legacy["scope"],
                                legacy["post_number"],
                                legacy["row_index"],
                                _serialize_json(legacy_posts, "posts"),
                                legacy["fields_json"],
                                legacy["required_changes"],
                                legacy["created_at"],
                            ),
                        )
                    connection.execute("DROP TABLE senior_change_requests")
                    connection.execute(
                        "ALTER TABLE senior_change_requests_v11_migration "
                        "RENAME TO senior_change_requests"
                    )

                if migrate_briefs:
                    legacy_briefs = connection.execute(
                        "SELECT * FROM design_briefs"
                    ).fetchall()
                    connection.execute(
                        "DROP TABLE IF EXISTS design_briefs_v11_migration"
                    )
                    connection.execute(
                        """
                        CREATE TABLE design_briefs_v11_migration (
                            id TEXT PRIMARY KEY,
                            campaign_id TEXT NOT NULL,
                            calendar_version_id TEXT NOT NULL,
                            content_hash TEXT NOT NULL CHECK (
                                length(content_hash)=64
                                AND content_hash NOT GLOB '*[^0-9a-f]*'
                            ),
                            post_number INTEGER NOT NULL CHECK (post_number > 0),
                            row_index INTEGER NOT NULL CHECK (row_index >= 0),
                            format TEXT NOT NULL,
                            brief_version INTEGER NOT NULL CHECK (brief_version > 0),
                            parent_design_brief_id TEXT,
                            revision_type TEXT NOT NULL CHECK (
                                revision_type IN (
                                    'generated','manual_edit','regenerated'
                                )
                            ),
                            revision_note TEXT NOT NULL,
                            brief_json TEXT NOT NULL,
                            generation_metadata_json TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            UNIQUE (
                                campaign_id,calendar_version_id,
                                post_number,brief_version
                            ),
                            FOREIGN KEY (campaign_id, calendar_version_id)
                                REFERENCES calendar_versions(campaign_id, id)
                                ON DELETE RESTRICT,
                            FOREIGN KEY (parent_design_brief_id)
                                REFERENCES design_briefs_v11_migration(id)
                                ON DELETE RESTRICT
                        )
                        """
                    )
                    for legacy in legacy_briefs:
                        connection.execute(
                            """
                            INSERT INTO design_briefs_v11_migration (
                                id,campaign_id,calendar_version_id,content_hash,
                                post_number,row_index,format,brief_version,
                                parent_design_brief_id,revision_type,revision_note,
                                brief_json,generation_metadata_json,created_at
                            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            """,
                            (
                                legacy["id"],
                                legacy["campaign_id"],
                                legacy["calendar_version_id"],
                                legacy["content_hash"],
                                legacy["post_number"],
                                legacy["row_index"],
                                legacy["format"],
                                1,
                                None,
                                "generated",
                                "",
                                legacy["brief_json"],
                                legacy["generation_metadata_json"],
                                legacy["created_at"],
                            ),
                        )
                    connection.execute("DROP TABLE design_briefs")
                    connection.execute(
                        "ALTER TABLE design_briefs_v11_migration "
                        "RENAME TO design_briefs"
                    )
                connection.commit()
            except Exception:
                if connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                connection.execute("PRAGMA foreign_keys = ON")

        connection.execute(
            "CREATE INDEX IF NOT EXISTS senior_change_requests_campaign_idx "
            "ON senior_change_requests(campaign_id,calendar_version_id,created_at)"
        )
        design_brief_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(design_briefs)"
            ).fetchall()
        }
        if "brief_version" in design_brief_columns:
            connection.execute(
                "CREATE INDEX IF NOT EXISTS design_briefs_version_idx "
                "ON design_briefs(campaign_id,calendar_version_id,"
                "post_number,brief_version)"
            )
        else:
            # The v11 migration below rebuilds legacy tables and replaces this
            # compatibility index inside the same initialization pass.
            connection.execute(
                "CREATE INDEX IF NOT EXISTS design_briefs_version_idx "
                "ON design_briefs(campaign_id,calendar_version_id,post_number)"
            )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS design_briefs_v11_no_update
            BEFORE UPDATE ON design_briefs
            BEGIN
                SELECT RAISE(ABORT, 'Design Brief versions are immutable');
            END
            """
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS design_briefs_v11_no_delete
            BEFORE DELETE ON design_briefs
            BEGIN
                SELECT RAISE(ABORT, 'Design Brief versions are append-only');
            END
            """
        )

        connection.execute(
            'CREATE INDEX IF NOT EXISTS campaigns_client_idx '
            'ON campaigns(client_id, created_at DESC)'
        )
        connection.execute(
            'CREATE INDEX IF NOT EXISTS campaigns_external_idx '
            'ON campaigns(external_id)'
        )

    @staticmethod
    def _ensure_v3_indexes_and_triggers(connection: sqlite3.Connection) -> None:
        statements = (
            "CREATE INDEX IF NOT EXISTS review_recipients_campaign_idx "
            "ON review_recipients(campaign_id,role)",
            "CREATE INDEX IF NOT EXISTS review_requests_campaign_idx "
            "ON review_requests(campaign_id,calendar_version_id,role,created_at)",
            "CREATE UNIQUE INDEX IF NOT EXISTS review_requests_one_active_stage "
            "ON review_requests(campaign_id,calendar_version_id,role) "
            "WHERE status IN ('pending','opened')",
            "CREATE INDEX IF NOT EXISTS notification_outbox_due_idx "
            "ON notification_outbox(status,available_at,created_at)",
            "CREATE INDEX IF NOT EXISTS approvals_v3_campaign_idx "
            "ON approvals(campaign_id,decided_at,id)",
        )
        for statement in statements:
            connection.execute(statement)
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS approvals_v3_no_update
            BEFORE UPDATE ON approvals
            BEGIN
                SELECT RAISE(ABORT, 'approval decisions are immutable');
            END
            """
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS approvals_v3_no_delete
            BEFORE DELETE ON approvals
            BEGIN
                SELECT RAISE(ABORT, 'approval decisions are append-only');
            END
            """
        )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._new_connection()
        try:
            yield connection
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _new_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._target,
            timeout=self.busy_timeout_ms / 1_000,
            uri=self._uri,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        return connection


def _normalize_client_name(name: str) -> tuple[str, str]:
    display = _required_text(name, "name", max_length=300)
    display = " ".join(unicodedata.normalize("NFKC", display).split())
    if not display:
        raise ValueError("name must not be empty.")
    return display, display.casefold()


def _canonical_uuid(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a UUID string.")
    try:
        parsed = UUID(value.strip())
    except (ValueError, AttributeError) as error:
        raise ValueError(f"{label} must be a valid UUID.") from error
    return str(parsed)


def _optional_identifier(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    return _required_text(value, label, max_length=300)


def _required_text(value: Any, label: str, *, max_length: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be text.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label} must not be empty.")
    if len(cleaned) > max_length:
        raise ValueError(f"{label} must be at most {max_length} characters.")
    return cleaned


def _bounded_optional_text(value: Any, label: str, *, max_length: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be text.")
    cleaned = value.strip()
    if len(cleaned) > max_length:
        raise ValueError(f"{label} must be at most {max_length} characters.")
    return cleaned


def _approval_choice(value: Any, label: str, choices: set[str]) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be text.")
    cleaned = value.strip().lower()
    if cleaned not in choices:
        allowed = ", ".join(sorted(choices))
        raise ValueError(f"Unsupported {label}. Use one of: {allowed}.")
    return cleaned


def _normalize_senior_change_request(
    value: Mapping[str, Any], *, required_changes: str
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TypeError("change_request must be an object.")
    scope = _approval_choice(value.get("scope"), "change scope", set(REVISION_SCOPES))
    raw_fields = value.get("fields")
    if isinstance(raw_fields, (str, bytes)) or not isinstance(raw_fields, Sequence):
        raise TypeError("change fields must be a list.")
    requested = {str(field).strip() for field in raw_fields if str(field).strip()}
    unknown = requested.difference(REVISION_FIELDS)
    if unknown:
        raise ValueError(f"Unsupported change field(s): {', '.join(sorted(unknown))}.")
    fields = [field for field in REVISION_FIELDS if field in requested]
    if not fields:
        raise ValueError("Select at least one field that needs changes.")

    clean_required = _required_text(
        required_changes,
        "required_changes",
        max_length=MAX_REVISION_DESCRIPTION_CHARS,
    )
    posts: list[dict[str, int]]
    if scope == "specific_post":
        post_number = value.get("post_number")
        row_index = value.get("row_index")
        if (
            not isinstance(post_number, int) or isinstance(post_number, bool)
            or post_number < 1
        ):
            raise ValueError("post_number must be a positive integer.")
        if (
            not isinstance(row_index, int) or isinstance(row_index, bool)
            or row_index < 0
        ):
            raise ValueError("row_index must be a non-negative integer.")
        posts = [{"post_number": post_number, "row_index": row_index}]
    elif scope == "specific_posts":
        raw_posts = value.get("posts")
        if (
            isinstance(raw_posts, (str, bytes, bytearray))
            or not isinstance(raw_posts, Sequence)
        ):
            raise TypeError("posts must be a list of selected post objects.")
        posts = []
        seen_post_numbers: set[int] = set()
        seen_row_indexes: set[int] = set()
        for raw_post in raw_posts:
            if not isinstance(raw_post, Mapping):
                raise TypeError("Each selected post must be an object.")
            selected_post_number = raw_post.get("post_number")
            selected_row_index = raw_post.get("row_index")
            if (
                not isinstance(selected_post_number, int)
                or isinstance(selected_post_number, bool)
                or selected_post_number < 1
            ):
                raise ValueError(
                    "Every selected post_number must be a positive integer."
                )
            if (
                not isinstance(selected_row_index, int)
                or isinstance(selected_row_index, bool)
                or selected_row_index < 0
            ):
                raise ValueError(
                    "Every selected row_index must be a non-negative integer."
                )
            if selected_post_number in seen_post_numbers:
                raise ValueError("A post can be selected only once.")
            if selected_row_index in seen_row_indexes:
                raise ValueError("A calendar row can be selected only once.")
            seen_post_numbers.add(selected_post_number)
            seen_row_indexes.add(selected_row_index)
            posts.append(
                {
                    "post_number": selected_post_number,
                    "row_index": selected_row_index,
                }
            )
        if len(posts) < 2:
            raise ValueError(
                "Select at least two posts, or use specific_post for one post."
            )
        posts.sort(key=lambda item: item["post_number"])
        post_number = None
        row_index = None
    else:
        post_number = None
        row_index = None
        posts = []

    return {
        "scope": scope,
        "post_number": post_number,
        "row_index": row_index,
        "posts": posts,
        "fields": fields,
        "required_changes": clean_required,
    }


def _sha256_hash(value: Any, label: str) -> str:
    if not isinstance(value, str) or SHA256_HEX_RE.fullmatch(value.strip()) is None:
        raise ValueError(f"{label} must be a lowercase SHA-256 hex digest.")
    return value.strip()


def _e164_phone(value: Any) -> str:
    if not isinstance(value, str) or E164_RE.fullmatch(value.strip()) is None:
        raise ValueError(
            "phone_e164 must start with + and contain 8 to 15 digits in total."
        )
    return value.strip()


def _utc_timestamp(value: Any, label: str) -> str:
    text = _required_text(value, label, max_length=100)
    iso_text = f"{text[:-1]}+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError as error:
        raise ValueError(f"{label} must be an ISO-8601 timestamp.") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{label} must include a timezone offset.")
    return (
        parsed.astimezone(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _future_utc_timestamp(value: Any, label: str) -> str:
    normalized = _utc_timestamp(value, label)
    if normalized <= _utc_now():
        raise ValueError(f"{label} must be in the future.")
    return normalized


def _dedupe_key(value: Any) -> str:
    key = _required_text(value, "outbox_dedupe_key", max_length=MAX_DEDUPE_KEY_CHARS)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", key) is None:
        raise ValueError(
            "outbox_dedupe_key must be an opaque identifier without spaces or PII."
        )
    if SHA256_HEX_RE.fullmatch(key) is not None:
        raise ValueError("outbox_dedupe_key must not be a token hash.")
    return key


def _next_review_request_spec(
    value: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TypeError("next_review_request must be a mapping.")
    allowed = {
        "recipient_id", "token_hash", "expires_at",
        "review_request_id", "outbox_dedupe_key",
    }
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(
            "Unsupported next_review_request field(s): " + ", ".join(sorted(unknown))
        )
    missing = {"recipient_id", "token_hash", "expires_at"} - set(value)
    if missing:
        raise ValueError(
            "Missing next_review_request field(s): " + ", ".join(sorted(missing))
        )
    request_id = value.get("review_request_id")
    dedupe = value.get("outbox_dedupe_key")
    return {
        "recipient_id": _canonical_uuid(value["recipient_id"], "recipient_id"),
        "token_hash": _sha256_hash(value["token_hash"], "token_hash"),
        "expires_at": _future_utc_timestamp(value["expires_at"], "expires_at"),
        "review_request_id": (
            _canonical_uuid(request_id, "review_request_id")
            if request_id else str(uuid4())
        ),
        "outbox_dedupe_key": _dedupe_key(dedupe) if dedupe is not None else None,
    }


def _require_mapping(
    value: Mapping[str, Any] | None, label: str
) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be a mapping.")
    result = dict(value)
    _serialize_json(result, label)
    return result


def _validate_headers(headers: Sequence[str]) -> list[str]:
    if isinstance(headers, (str, bytes, bytearray)) or not isinstance(headers, Sequence):
        raise TypeError("headers must be a sequence of text values.")
    result = [_required_text(header, "header", max_length=200) for header in headers]
    if not result:
        raise ValueError("headers must not be empty.")
    if len({header.casefold() for header in result}) != len(result):
        raise ValueError("headers must not contain duplicate names.")
    return result


def _validate_rows(rows: Sequence[Any]) -> list[Any]:
    if isinstance(rows, (str, bytes, bytearray)) or not isinstance(rows, Sequence):
        raise TypeError("rows must be a sequence.")
    result = list(rows)
    _serialize_json(result, "rows")
    return result


def _validate_marketing_draft_edit(
    source_headers: Sequence[Any],
    source_rows: Sequence[Any],
    edited_headers: Sequence[Any],
    edited_rows: Sequence[Any],
) -> None:
    """Restrict marketing edits to supported copy fields on existing posts."""

    normalized_source_headers = list(
        require_supported_calendar_headers(source_headers)
    )
    normalized_edited_headers = list(
        require_supported_calendar_headers(edited_headers)
    )
    if normalized_edited_headers != normalized_source_headers:
        raise StoreConflict("Marketing draft headers cannot be changed.")
    if len(edited_rows) != len(source_rows):
        raise StoreConflict("Marketing draft posts cannot be added or removed.")
    if list(edited_rows) == list(source_rows):
        raise StoreConflict("The marketing draft has no content changes to save.")

    editable_indexes = {
        normalized_source_headers.index(field)
        for field in REVISION_FIELDS
        if field in normalized_source_headers
    }
    format_index = normalized_source_headers.index("Format")
    script_index = (
        normalized_source_headers.index("Reel Script")
        if "Reel Script" in normalized_source_headers
        else None
    )
    expected_columns = len(normalized_source_headers)
    for row_index, (source_row, edited_row) in enumerate(
        zip(source_rows, edited_rows)
    ):
        source_is_content = (
            isinstance(source_row, list) and len(source_row) == expected_columns
        )
        edited_is_content = (
            isinstance(edited_row, list) and len(edited_row) == expected_columns
        )
        if source_is_content != edited_is_content:
            raise StoreConflict(
                f"Marketing draft row {row_index + 1} changed its structure."
            )
        if not source_is_content:
            if edited_row != source_row:
                raise StoreConflict(
                    "Only content-post copy fields can be edited in a marketing draft."
                )
            continue
        changed_indexes = {
            index
            for index, (before, after) in enumerate(zip(source_row, edited_row))
            if before != after
        }
        if not changed_indexes.issubset(editable_indexes):
            raise StoreConflict(
                "Only Content Idea, SEO Keyword Focus, CTA, Caption, and "
                "Reel Script may be edited in a marketing draft."
            )
        for changed_index in changed_indexes:
            changed_value = edited_row[changed_index]
            if not isinstance(changed_value, str) or not changed_value.strip():
                raise StoreConflict(
                    "Edited marketing copy must be non-empty text."
                )
        if (
            script_index is not None
            and script_index in changed_indexes
            and str(source_row[format_index]).strip().casefold()
            not in REEL_SCRIPT_FORMATS
        ):
            raise StoreConflict(
                "Reel Script can be edited only for Reel or Video posts."
            )
        if script_index is not None:
            is_reel = (
                str(source_row[format_index]).strip().casefold()
                in REEL_SCRIPT_FORMATS
            )
            edited_script = str(edited_row[script_index]).strip()
            if not is_reel and edited_script != REEL_SCRIPT_NOT_APPLICABLE:
                raise StoreConflict(
                    "Non-Reel posts must keep Reel Script as Not applicable."
                )
            if is_reel and edited_script.casefold() in {
                "n/a", "na", "-", REEL_SCRIPT_NOT_APPLICABLE.casefold()
            }:
                raise StoreConflict("Reel and Video posts require a usable Reel Script.")


def _validate_status(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("status must be text.")
    status = value.strip().lower()
    if status not in CAMPAIGN_STATUSES:
        choices = ", ".join(sorted(CAMPAIGN_STATUSES))
        raise ValueError(f"Unsupported campaign status. Use one of: {choices}.")
    return status


def _validate_optional_status(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    try:
        return _validate_status(value)
    except (TypeError, ValueError) as error:
        raise type(error)(f"Invalid {label}: {error}") from error


def _calendar_content_hash(
    headers: Sequence[str],
    rows: Sequence[Any],
    client_metadata: Mapping[str, Any],
    generation_metadata: Mapping[str, Any],
) -> str:
    """Return a deterministic SHA-256 digest of immutable calendar content."""

    payload = {
        "headers": list(headers),
        "rows": list(rows),
        "client_metadata": dict(client_metadata),
        "generation_metadata": dict(generation_metadata),
    }
    canonical_json = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def _serialize_json(value: Any, label: str) -> str:
    _validate_json_value(value, label)
    try:
        serialized = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} must contain valid JSON values.") from error
    if len(serialized) > MAX_JSON_CHARS:
        raise ValueError(f"{label} is too large to store in SQLite.")
    return serialized


def _validate_json_value(value: Any, label: str, path: str = "$") -> None:
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError(
            f"{label} contains raw binary data at {path}; store a document ID instead."
        )
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{label} contains a non-finite number at {path}.")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{label} contains a non-text key at {path}.")
            _validate_json_value(item, label, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _validate_json_value(item, label, f"{path}[{index}]")
        return
    raise TypeError(
        f"{label} contains unsupported value {type(value).__name__} at {path}."
    )


def _deserialize_json(value: str) -> Any:
    return json.loads(value)


def _reject_sensitive_event_details(value: Any, path: str = "details") -> None:
    """Keep WhatsApp PII and review secrets out of the generic event stream."""

    if isinstance(value, Mapping):
        for key, item in value.items():
            lowered = str(key).strip().lower()
            compact = lowered.replace("-", "_")
            if "phone" in compact or compact in {
                "token", "raw_token", "review_token", "access_token",
                "session", "session_token", "session_hash", "token_hash",
                "authorization",
            } or compact.endswith("_token"):
                raise ValueError(
                    f"Sensitive review data is not allowed in workflow events ({path}.{key})."
                )
            _reject_sensitive_event_details(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_sensitive_event_details(item, f"{path}[{index}]")
        return
    if isinstance(value, str):
        stripped = value.strip()
        if E164_RE.fullmatch(stripped) or stripped.lower().startswith("bearer "):
            raise ValueError(
                f"Sensitive review data is not allowed in workflow events ({path})."
            )


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _row_exists(connection: sqlite3.Connection, table: str, record_id: str) -> bool:
    if table == "clients":
        query = "SELECT 1 FROM clients WHERE id = ?"
    elif table == "campaigns":
        query = "SELECT 1 FROM campaigns WHERE id = ?"
    else:  # Defensive guard: table identifiers must never come from a caller.
        raise ValueError("Unsupported internal table lookup.")
    return (
        connection.execute(query, (record_id,)).fetchone() is not None
    )


def _client_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "normalized_name": row["normalized_name"],
        "metadata": _deserialize_json(row["metadata_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _campaign_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "client_id": row["client_id"],
        "external_id": row["external_id"],
        "request_id": row["request_id"],
        "status": row["status"],
        "intake": _deserialize_json(row["intake_json"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _calendar_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "version": row["version"],
        "headers": _deserialize_json(row["headers_json"]),
        "rows": _deserialize_json(row["rows_json"]),
        "client_metadata": _deserialize_json(row["client_metadata_json"]),
        "generation_metadata": _deserialize_json(row["generation_metadata_json"]),
        "content_hash": row["content_hash"],
        "created_at": row["created_at"],
    }


def _event_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "event_type": row["event_type"],
        "from_status": row["from_status"],
        "to_status": row["to_status"],
        "details": _deserialize_json(row["details_json"]),
        "created_at": row["created_at"],
    }


def _approval_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "calendar_version_id": row["calendar_version_id"],
        "role": row["role"],
        "decision": row["decision"],
        "approver_name": row["approver_name"],
        "approver_email": row["approver_email"],
        "approver_phone_e164": row["approver_phone_e164"],
        "identity_channel": row["identity_channel"],
        "review_request_id": row["review_request_id"],
        "feedback": row["feedback"],
        "content_hash": row["content_hash"],
        "decided_at": row["decided_at"],
    }


def _design_brief_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "calendar_version_id": row["calendar_version_id"],
        "content_hash": row["content_hash"],
        "post_number": row["post_number"],
        "row_index": row["row_index"],
        "format": row["format"],
        "brief_version": row["brief_version"],
        "parent_design_brief_id": row["parent_design_brief_id"],
        "revision_type": row["revision_type"],
        "revision_note": row["revision_note"],
        "brief": _deserialize_json(row["brief_json"]),
        "generation_metadata": _deserialize_json(row["generation_metadata_json"]),
        "created_at": row["created_at"],
    }



def _creative_asset_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "calendar_version_id": row["calendar_version_id"],
        "content_hash": row["content_hash"],
        "design_brief_id": row["design_brief_id"],
        "post_number": row["post_number"],
        "row_index": row["row_index"],
        "format": row["format"],
        "asset_version": row["asset_version"],
        "source_type": row["source_type"],
        "file_name": row["file_name"],
        "mime_type": row["mime_type"],
        "storage_path": row["storage_path"],
        "file_sha256": row["file_sha256"],
        "file_size": row["file_size"],
        "design_prompt": row["design_prompt"],
        "source_provider": row["source_provider"],
        "source_model": row["source_model"],
        "source_request_id": row["source_request_id"],
        "source_metadata": _deserialize_json(row["source_metadata_json"]),
        "created_at": row["created_at"],
    }


def _design_review_link_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "creative_asset_id": row["creative_asset_id"],
        "campaign_id": row["campaign_id"],
        "calendar_version_id": row["calendar_version_id"],
        "post_number": row["post_number"],
        "asset_hash": row["asset_hash"],
        "status": row["status"],
        "expires_at": row["expires_at"],
        "opened_at": row["opened_at"],
        "decided_at": row["decided_at"],
        "revoked_at": row["revoked_at"],
        "created_at": row["created_at"],
    }


def _design_approval_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "creative_asset_id": row["creative_asset_id"],
        "campaign_id": row["campaign_id"],
        "calendar_version_id": row["calendar_version_id"],
        "post_number": row["post_number"],
        "decision": row["decision"],
        "approver_name": row["approver_name"],
        "approver_email": row["approver_email"],
        "feedback": row["feedback"],
        "change_fields": _deserialize_json(row["change_fields_json"]),
        "asset_hash": row["asset_hash"],
        "decided_at": row["decided_at"],
    }


def _senior_change_request_from_row(row: sqlite3.Row) -> dict[str, Any]:
    posts = _deserialize_json(row["posts_json"])
    if not posts and row["scope"] == "specific_post":
        # Defensive projection for any hand-built/partial-v11 database. Normal
        # migrations populate this value, while legacy scalar reads remain intact.
        posts = [
            {
                "post_number": row["post_number"],
                "row_index": row["row_index"],
            }
        ]
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "calendar_version_id": row["calendar_version_id"],
        "approval_id": row["approval_id"],
        "scope": row["scope"],
        "post_number": row["post_number"],
        "row_index": row["row_index"],
        "posts": posts,
        "post_numbers": [item["post_number"] for item in posts],
        "fields": _deserialize_json(row["fields_json"]),
        "required_changes": row["required_changes"],
        "created_at": row["created_at"],
    }


def _senior_review_link_from_row(row: sqlite3.Row) -> dict[str, Any]:
    # The capability token hash is intentionally omitted from normal return values.
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "calendar_version_id": row["calendar_version_id"],
        "content_hash": row["content_hash"],
        "status": row["status"],
        "expires_at": row["expires_at"],
        "opened_at": row["opened_at"],
        "decided_at": row["decided_at"],
        "revoked_at": row["revoked_at"],
        "created_at": row["created_at"],
    }


def _review_recipient_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "role": row["role"],
        "display_name": row["display_name"],
        "phone_e164": row["phone_e164"],
        "consent_at": row["consent_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _review_request_from_row(row: sqlite3.Row) -> dict[str, Any]:
    # The credential hash is intentionally omitted from ordinary return values.
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "calendar_version_id": row["calendar_version_id"],
        "content_hash": row["content_hash"],
        "role": row["role"],
        "recipient_id": row["recipient_id"],
        "status": row["status"],
        "expires_at": row["expires_at"],
        "opened_at": row["opened_at"],
        "decided_at": row["decided_at"],
        "revoked_at": row["revoked_at"],
        "created_at": row["created_at"],
    }


def _review_session_from_row(row: sqlite3.Row) -> dict[str, Any]:
    # The session credential hash is intentionally omitted from return values.
    return {
        "id": row["id"],
        "review_request_id": row["review_request_id"],
        "expires_at": row["expires_at"],
        "consumed_at": row["consumed_at"],
        "created_at": row["created_at"],
    }


def _notification_outbox_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "review_request_id": row["review_request_id"],
        "dedupe_key": row["dedupe_key"],
        "status": row["status"],
        "attempt_count": row["attempt_count"],
        "provider_message_id": row["provider_message_id"],
        "available_at": row["available_at"],
        "claimed_at": row["claimed_at"],
        "sent_at": row["sent_at"],
        "last_error_code": row["last_error_code"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
