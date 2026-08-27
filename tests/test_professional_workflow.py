import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from campaign_store import CampaignStore, StoreConflict
from senior_review_links import generate_review_token, hash_review_token


HEADERS = [
    "Date",
    "Platform",
    "Pillar",
    "Format",
    "Content Idea",
    "SEO Keyword Focus",
    "CTA",
    "Caption",
    "Reel Script",
    "Content Status",
]
ROWS = [
    [
        "Mon, Aug 24",
        "Instagram",
        "Educational",
        "Image",
        "Buyer checklist",
        "buyer checklist",
        "Learn more",
        "Three checks for your next home.",
        "Not applicable",
        "Ready for Senior Review",
    ],
    [
        "Wed, Aug 26",
        "Instagram",
        "Educational",
        "Reel",
        "Site visit walkthrough",
        "site visit",
        "Save this",
        "Take this checklist to your site visit.",
        "Hook: Start here; Scene 1: Inspect; CTA: Save this",
        "Ready for Senior Review",
    ],
    [
        "Fri, Aug 28",
        "LinkedIn",
        "Trust",
        "Image",
        "Documentation guide",
        "property documents",
        "Book a call",
        "Documents worth checking before you commit.",
        "Not applicable",
        "Ready for Senior Review",
    ],
]


def _future_iso() -> str:
    return (
        datetime.now(timezone.utc) + timedelta(hours=2)
    ).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _make_store(tmp_path, *, marketing_draft=False):
    store = CampaignStore(tmp_path / "campaigns.sqlite3")
    client = store.upsert_client("ABC Realty", {"industry": "Real Estate"})
    campaign = store.create_campaign(client["id"], {"goal": "Leads"})
    version = store.complete_generation(
        campaign["id"],
        HEADERS,
        ROWS,
        client_metadata={"client_name": "ABC Realty", "tone": "Professional"},
        generation_metadata={"provider": "test", "request_id": "generation-1"},
        marketing_draft=marketing_draft,
    )
    return store, campaign, version


def _briefs():
    return [
        {
            "post_number": 1,
            "format": "Image",
            "creative_objective": "Educate buyers.",
            "main_headline": "Buyer Checklist",
            "visual_concept": "Couple using a checklist.",
            "on_visual_text": "3 checks before buying",
            "visual_style": "Clean and premium.",
            "brand_placement": "Logo bottom-right.",
            "cta_placement": "CTA at bottom.",
            "asset_guidance": "Generic residential exterior.",
            "format_details": {"image_direction": "Hero plus checklist cards."},
        },
        {
            "post_number": 2,
            "format": "Reel",
            "creative_objective": "Explain a site visit.",
            "main_headline": "Site Visit Checklist",
            "visual_concept": "Walkthrough with overlays.",
            "on_visual_text": "Save this checklist",
            "visual_style": "Fast and practical.",
            "brand_placement": "Small watermark.",
            "cta_placement": "End card.",
            "asset_guidance": "Generic property B-roll.",
            "format_details": {
                "scene_plan": ["Hook", "Checklist", "CTA"],
                "b_roll": "Entrance and common areas.",
                "transitions": "Simple hard cuts.",
                "thumbnail_idea": "Checklist over property image.",
            },
        },
        {
            "post_number": 3,
            "format": "Image",
            "creative_objective": "Build documentation confidence.",
            "main_headline": "Document Guide",
            "visual_concept": "Organized document folder.",
            "on_visual_text": "Documents to verify",
            "visual_style": "Editorial and trustworthy.",
            "brand_placement": "Logo bottom-right.",
            "cta_placement": "CTA in footer.",
            "asset_guidance": "Generic document imagery.",
            "format_details": {"image_direction": "Document stack with labels."},
        },
    ]


def test_marketing_draft_is_immutable_optimistic_and_explicitly_submitted(tmp_path):
    store, campaign, generated = _make_store(tmp_path, marketing_draft=True)
    try:
        assert store.get_campaign(campaign["id"])["status"] == "marketing_draft"
        edited_rows = [row.copy() for row in ROWS]
        edited_rows[0][6] = "Download the checklist"
        edited = store.save_marketing_draft_version(
            campaign["id"],
            HEADERS,
            edited_rows,
            expected_calendar_version_id=generated["id"],
            generation_metadata={"editor": "marketing", "action": "manual_edit"},
        )

        assert edited["version"] == 2
        assert edited["client_metadata"] == generated["client_metadata"]
        assert store.list_calendar_versions(campaign["id"])[0]["rows"] == ROWS
        with pytest.raises(StoreConflict, match="changed after it was loaded"):
            store.save_marketing_draft_version(
                campaign["id"],
                HEADERS,
                edited_rows,
                expected_calendar_version_id=generated["id"],
            )
        with pytest.raises(StoreConflict, match="no content changes"):
            store.save_marketing_draft_version(
                campaign["id"],
                HEADERS,
                edited_rows,
                expected_calendar_version_id=edited["id"],
            )

        submitted = store.submit_marketing_draft_for_review(
            campaign["id"], edited["id"]
        )
        assert submitted["status"] == "pending_senior_review"
        assert store.list_events(campaign["id"])[-1]["event_type"] == (
            "marketing_draft_submitted"
        )
    finally:
        store.close()


def test_editing_submitted_draft_revokes_stale_review_link(tmp_path):
    store, campaign, generated = _make_store(tmp_path, marketing_draft=True)
    try:
        store.submit_marketing_draft_for_review(campaign["id"], generated["id"])
        token_hash = hash_review_token(generate_review_token())
        store.create_senior_review_link(
            campaign["id"], generated["id"], token_hash, _future_iso()
        )
        edited_rows = [row.copy() for row in ROWS]
        edited_rows[1][7] = "Use this checklist during every site visit."
        revised = store.save_marketing_draft_version(
            campaign["id"],
            HEADERS,
            edited_rows,
            expected_calendar_version_id=generated["id"],
        )
        assert revised["version"] == 2
        assert store.get_campaign(campaign["id"])["status"] == "marketing_draft"
        with pytest.raises(StoreConflict, match="no longer active"):
            store.get_senior_review_link_bundle(token_hash)
    finally:
        store.close()


def test_multi_post_senior_change_request_preserves_structured_targets(tmp_path):
    store, campaign, version = _make_store(tmp_path)
    try:
        token_hash = hash_review_token(generate_review_token())
        store.create_senior_review_link(
            campaign["id"], version["id"], token_hash, _future_iso()
        )
        result = store.decide_senior_review_link(
            token_hash,
            "rejected",
            "Senior Reviewer",
            "senior@example.com",
            "Use stronger conversion CTAs on the selected posts.",
            change_request={
                "scope": "specific_posts",
                "posts": [
                    {"post_number": 3, "row_index": 2},
                    {"post_number": 1, "row_index": 0},
                ],
                "fields": ["CTA"],
            },
        )
        request = result["change_request"]
        assert request["scope"] == "specific_posts"
        assert request["post_number"] is None
        assert request["row_index"] is None
        assert request["post_numbers"] == [1, 3]
        assert request["posts"] == [
            {"post_number": 1, "row_index": 0},
            {"post_number": 3, "row_index": 2},
        ]
        assert store.get_senior_change_request(
            campaign["id"], version["id"]
        ) == request
    finally:
        store.close()


def test_design_brief_revisions_are_append_only_latest_and_creative_safe(tmp_path):
    store, campaign, version = _make_store(tmp_path)
    try:
        store.record_approval(
            campaign["id"],
            version["id"],
            "senior",
            "approved",
            "Senior",
            "senior@example.com",
            senior_is_final=True,
        )
        initial = store.save_design_briefs(
            campaign["id"], version["id"], version["content_hash"], _briefs()
        )
        revised_payload = dict(initial[0]["brief"])
        revised_payload["main_headline"] = "The Smart Buyer Checklist"
        revised = store.revise_design_brief(
            campaign["id"],
            version["id"],
            version["content_hash"],
            1,
            revised_payload,
            expected_brief_id=initial[0]["id"],
            expected_brief_version=1,
            revision_type="manual_edit",
            revision_note="Tighten the headline.",
        )

        assert revised["brief_version"] == 2
        assert revised["parent_design_brief_id"] == initial[0]["id"]
        assert initial[0]["brief"]["main_headline"] == "Buyer Checklist"
        latest = store.list_latest_design_briefs(campaign["id"], version["id"])
        assert [item["brief_version"] for item in latest] == [2, 1, 1]
        history = store.list_design_brief_history(campaign["id"], version["id"])
        assert [(item["post_number"], item["brief_version"]) for item in history] == [
            (1, 1),
            (1, 2),
            (2, 1),
            (3, 1),
        ]
        with pytest.raises(StoreConflict, match="changed after it was loaded"):
            store.revise_design_brief(
                campaign["id"],
                version["id"],
                version["content_hash"],
                1,
                revised_payload,
                expected_brief_id=initial[0]["id"],
            )

        creative = store.save_creative_asset(
            campaign["id"],
            version["id"],
            version["content_hash"],
            1,
            file_name="buyer-checklist.png",
            mime_type="image/png",
            storage_path="creatives/buyer-checklist.png",
            file_sha256=hashlib.sha256(b"creative-v1").hexdigest(),
            file_size=1_024,
        )
        assert creative["design_brief_id"] == revised["id"]
        blocked_payload = dict(revised_payload)
        blocked_payload["main_headline"] = "Another headline"
        with pytest.raises(StoreConflict, match="creative work has started"):
            store.revise_design_brief(
                campaign["id"],
                version["id"],
                version["content_hash"],
                1,
                blocked_payload,
                expected_brief_id=revised["id"],
                expected_brief_version=2,
            )
        assert len(store.list_design_brief_history(campaign["id"], version["id"])) == 4
    finally:
        store.close()


def test_v10_workflow_data_migrates_and_reopens_idempotently(tmp_path):
    database_path = tmp_path / "campaigns.sqlite3"
    store, rejected_campaign, rejected_version = _make_store(tmp_path)
    try:
        token_hash = hash_review_token(generate_review_token())
        store.create_senior_review_link(
            rejected_campaign["id"], rejected_version["id"], token_hash, _future_iso()
        )
        store.decide_senior_review_link(
            token_hash,
            "rejected",
            "Senior",
            "senior@example.com",
            "Rewrite this post's CTA.",
            change_request={
                "scope": "specific_post",
                "post_number": 1,
                "row_index": 0,
                "fields": ["CTA"],
            },
        )

        approved_campaign = store.create_campaign(
            rejected_campaign["client_id"], {"goal": "Awareness"}
        )
        approved_version = store.complete_generation(
            approved_campaign["id"], HEADERS, ROWS
        )
        store.record_approval(
            approved_campaign["id"],
            approved_version["id"],
            "senior",
            "approved",
            "Senior",
            "senior@example.com",
            senior_is_final=True,
        )
        initial_briefs = store.save_design_briefs(
            approved_campaign["id"],
            approved_version["id"],
            approved_version["content_hash"],
            _briefs(),
        )
        creative = store.save_creative_asset(
            approved_campaign["id"],
            approved_version["id"],
            approved_version["content_hash"],
            1,
            file_name="legacy.png",
            mime_type="image/png",
            storage_path="creatives/legacy.png",
            file_sha256=hashlib.sha256(b"legacy-creative").hexdigest(),
            file_size=2_048,
        )
    finally:
        store.close()

    with sqlite3.connect(database_path) as connection:
        connection.executescript(
            """
            PRAGMA foreign_keys=OFF;
            DROP TRIGGER IF EXISTS design_briefs_v11_no_update;
            DROP TRIGGER IF EXISTS design_briefs_v11_no_delete;

            CREATE TABLE campaigns_v10_restore (
                id TEXT PRIMARY KEY,
                client_id TEXT NOT NULL,
                external_id TEXT,
                request_id TEXT UNIQUE,
                status TEXT NOT NULL CHECK (status IN (
                    'generating','generation_unknown','pending_senior_review',
                    'pending_client_review','revision_required','fully_approved',
                    'pending_review','approved','rejected','generation_failed'
                )),
                intake_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE RESTRICT
            );
            INSERT INTO campaigns_v10_restore
            SELECT id,client_id,external_id,request_id,status,intake_json,
                   created_at,updated_at FROM campaigns;
            DROP TABLE campaigns;
            ALTER TABLE campaigns_v10_restore RENAME TO campaigns;

            CREATE TABLE senior_change_requests_v10_restore (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                calendar_version_id TEXT NOT NULL,
                approval_id TEXT NOT NULL UNIQUE,
                scope TEXT NOT NULL CHECK (
                    scope IN ('specific_post','whole_calendar')
                ),
                post_number INTEGER,
                row_index INTEGER,
                fields_json TEXT NOT NULL,
                required_changes TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (campaign_id,calendar_version_id)
                    REFERENCES calendar_versions(campaign_id,id) ON DELETE RESTRICT,
                FOREIGN KEY (approval_id) REFERENCES approvals(id) ON DELETE RESTRICT
            );
            INSERT INTO senior_change_requests_v10_restore
            SELECT id,campaign_id,calendar_version_id,approval_id,scope,
                   post_number,row_index,fields_json,required_changes,created_at
            FROM senior_change_requests;
            DROP TABLE senior_change_requests;
            ALTER TABLE senior_change_requests_v10_restore
                RENAME TO senior_change_requests;

            CREATE TABLE design_briefs_v10_restore (
                id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                calendar_version_id TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                post_number INTEGER NOT NULL,
                row_index INTEGER NOT NULL,
                format TEXT NOT NULL,
                brief_json TEXT NOT NULL,
                generation_metadata_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (campaign_id,calendar_version_id,post_number),
                FOREIGN KEY (campaign_id,calendar_version_id)
                    REFERENCES calendar_versions(campaign_id,id) ON DELETE RESTRICT
            );
            INSERT INTO design_briefs_v10_restore
            SELECT id,campaign_id,calendar_version_id,content_hash,post_number,
                   row_index,format,brief_json,generation_metadata_json,created_at
            FROM design_briefs;
            DROP TABLE design_briefs;
            ALTER TABLE design_briefs_v10_restore RENAME TO design_briefs;
            PRAGMA user_version=10;
            """
        )

    with CampaignStore(database_path) as migrated:
        legacy_change = migrated.get_senior_change_request(
            rejected_campaign["id"], rejected_version["id"]
        )
        assert legacy_change["scope"] == "specific_post"
        assert legacy_change["posts"] == [
            {"post_number": 1, "row_index": 0}
        ]
        migrated_briefs = migrated.list_design_briefs(
            approved_campaign["id"], approved_version["id"]
        )
        assert [item["brief_version"] for item in migrated_briefs] == [1, 1, 1]
        assert migrated_briefs[0]["id"] == initial_briefs[0]["id"]
        assert migrated.get_creative_asset(creative["id"])["design_brief_id"] == (
            initial_briefs[0]["id"]
        )
        with migrated._connection() as connection:
            campaign_indexes = {
                row[0]
                for row in connection.execute(
                    'SELECT name FROM sqlite_master WHERE type=? AND tbl_name=?',
                    ('index', 'campaigns'),
                ).fetchall()
            }
            assert {
                'campaigns_client_idx',
                'campaigns_external_idx',
            }.issubset(campaign_indexes)
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    with CampaignStore(database_path) as reopened:
        assert reopened.get_creative_asset(creative["id"])["id"] == creative["id"]
