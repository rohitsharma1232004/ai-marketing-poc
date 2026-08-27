import copy
import json

import pytest

from design_brief import (
    DESIGN_STATUS_BRIEF_READY,
    DESIGN_STATUS_LOCKED,
    DESIGN_STATUS_NOT_GENERATED,
    build_design_brief_prompt,
    build_design_brief_revision_prompt,
    display_design_brief_sections,
    editable_design_brief_fields,
    list_design_source_posts,
    merge_design_brief_fields,
    normalize_design_brief,
    parse_design_brief_response,
)


PREFIX = "__WEEK_HEADING__:"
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
    [PREFIX + "Week 1"],
    [
        "Mon, Aug 24",
        "Instagram",
        "Educational",
        "Image",
        "Explain first-home checks",
        "first home Faridabad",
        "DM HOME",
        "Buying your first home? Start with these checks.",
        "Not applicable",
        "Ready for Senior Review",
    ],
    [
        "Wed, Aug 26",
        "Instagram",
        "Educational",
        "Reel",
        "Explain site visit checks",
        "site visit checklist",
        "Save this reel",
        "Use this checklist on your next site visit.",
        "Hook: Before you visit; Scene 1: Check access; CTA: Save this reel",
        "Ready for Senior Review",
    ],
]


def image_brief():
    return {
        "post_number": 1,
        "format": "Image",
        "creative_objective": "Educate first-home buyers.",
        "main_headline": "3 Checks Before Your First Home",
        "visual_concept": "Young couple reviewing a property checklist.",
        "on_visual_text": "3 checks before you buy",
        "visual_style": "Clean, premium, trustworthy.",
        "brand_placement": "Logo bottom-right.",
        "cta_placement": "CTA strip at the bottom.",
        "asset_guidance": "Use a modern residential exterior and couple.",
        "format_details": {"image_direction": "Single hero image with checklist cards."},
    }


def reel_brief():
    return {
        "post_number": 2,
        "format": "Reel",
        "creative_objective": "Make site-visit checks easy to remember.",
        "main_headline": "Site Visit Checklist",
        "visual_concept": "Fast walkthrough with checklist overlays.",
        "on_visual_text": "Save this before your next site visit",
        "visual_style": "Fast, clean, practical.",
        "brand_placement": "Small logo watermark throughout.",
        "cta_placement": "Final end card.",
        "asset_guidance": "Use generic residential B-roll without unapproved claims.",
        "format_details": {
            "scene_plan": ["Hook at property entrance", "Checklist overlay", "CTA end card"],
            "b_roll": "Entrance, common area, approach road.",
            "transitions": "Simple hard cuts synced to checklist points.",
            "thumbnail_idea": "Checklist graphic with property background.",
        },
    }


def test_source_posts_skip_week_heading_and_preserve_indices():
    posts = list_design_source_posts(HEADERS, ROWS, week_heading_prefix=PREFIX)
    assert [post["post_number"] for post in posts] == [1, 2]
    assert [post["row_index"] for post in posts] == [1, 2]
    assert posts[1]["format"] == "Reel"
    assert "Content Status" not in posts[0]["content"]


def test_prompt_contains_approved_data_but_not_status():
    prompt, posts = build_design_brief_prompt(
        HEADERS,
        ROWS,
        week_heading_prefix=PREFIX,
        client_metadata={"business": "Real Estate", "tone": "Professional"},
        campaign_intake={"goal": "Leads", "language": "Hinglish"},
    )
    assert len(posts) == 2
    assert "Explain first-home checks" in prompt
    assert "Ready for Senior Review" not in prompt
    assert "DATA ONLY" in prompt


def test_parse_valid_format_specific_response():
    posts = list_design_source_posts(HEADERS, ROWS, week_heading_prefix=PREFIX)
    payload = json.dumps({"design_briefs": [image_brief(), reel_brief()]})
    parsed = parse_design_brief_response(payload, source_posts=posts)
    assert parsed[0]["format_details"]["image_direction"]
    assert len(parsed[1]["format_details"]["scene_plan"]) == 3


def test_editable_design_brief_fields_are_format_aware_and_canonical():
    image_fields = editable_design_brief_fields(image_brief())
    reel_fields = editable_design_brief_fields(reel_brief())
    assert image_fields[:2] == ("creative_objective", "main_headline")
    assert image_fields[-1] == "image_direction"
    assert "scene_plan" not in image_fields
    assert reel_fields[-4:] == (
        "scene_plan", "b_roll", "transitions", "thumbnail_idea",
    )
    assert "image_direction" not in reel_fields


def test_merge_design_brief_fields_changes_only_selected_fields_and_is_pure():
    current = reel_brief()
    original = copy.deepcopy(current)
    replacement = copy.deepcopy(current)
    replacement["main_headline"] = "A Sharper Site Visit Checklist"
    replacement["visual_style"] = "Model tried to replace protected style."
    replacement["format_details"]["scene_plan"] = [
        "New hook", "Three checks", "Save CTA",
    ]
    replacement["format_details"]["transitions"] = "Wrong protected value."
    merged = merge_design_brief_fields(
        current,
        replacement,
        fields_to_change=["main_headline", "scene_plan"],
    )
    assert current == original
    assert merged["main_headline"] == "A Sharper Site Visit Checklist"
    assert merged["format_details"]["scene_plan"] == [
        "New hook", "Three checks", "Save CTA",
    ]
    assert merged["visual_style"] == original["visual_style"]
    assert merged["format_details"]["transitions"] == original["format_details"]["transitions"]


def test_design_brief_field_merge_rejects_invalid_selection_and_binding():
    with pytest.raises(ValueError, match="at least one"):
        merge_design_brief_fields(image_brief(), image_brief(), fields_to_change=[])
    with pytest.raises(ValueError, match="Unsupported"):
        merge_design_brief_fields(
            image_brief(), image_brief(), fields_to_change=["scene_plan"]
        )
    wrong_post = image_brief()
    wrong_post["post_number"] = 2
    with pytest.raises(ValueError, match="post_number"):
        merge_design_brief_fields(
            image_brief(), wrong_post, fields_to_change=["main_headline"]
        )


def test_revision_prompt_and_parser_bind_nonfirst_post_to_approved_source():
    posts = list_design_source_posts(HEADERS, ROWS, week_heading_prefix=PREFIX)
    approved = copy.deepcopy(posts[1])
    approved["content"]["Content Status"] = "must not enter prompt"
    prompt, source_posts = build_design_brief_revision_prompt(
        reel_brief(),
        approved,
        fields_to_change=["scene_plan", "thumbnail_idea"],
        revision_instructions="Simplify the sequence and cover.",
        client_metadata={"business": "Real Estate"},
        brand_context="Use navy and amber.",
    )
    assert source_posts[0]["post_number"] == 2
    assert "Keep post_number 2" in prompt
    assert "scene_plan, thumbnail_idea" in prompt
    assert "Explain site visit checks" in prompt
    assert "Use navy and amber" in prompt
    assert "must not enter prompt" not in prompt
    payload = json.dumps({"design_briefs": [reel_brief()]})
    parsed = parse_design_brief_response(payload, source_posts=source_posts)
    assert parsed[0]["post_number"] == 2


def test_revision_prompt_rejects_wrong_binding_and_bad_requests():
    posts = list_design_source_posts(HEADERS, ROWS, week_heading_prefix=PREFIX)
    wrong = copy.deepcopy(posts[1])
    wrong["post_number"] = 1
    with pytest.raises(ValueError, match="approved post"):
        build_design_brief_revision_prompt(
            reel_brief(), wrong, fields_to_change=["scene_plan"],
            revision_instructions="Simplify it.",
        )
    with pytest.raises(TypeError, match="list"):
        build_design_brief_revision_prompt(
            reel_brief(), posts[1], fields_to_change="scene_plan",
            revision_instructions="Simplify it.",
        )
    with pytest.raises(ValueError, match="at least one"):
        build_design_brief_revision_prompt(
            reel_brief(), posts[1], fields_to_change=[],
            revision_instructions="Simplify it.",
        )
    with pytest.raises(ValueError, match="must not be empty"):
        build_design_brief_revision_prompt(
            reel_brief(), posts[1], fields_to_change=["scene_plan"],
            revision_instructions="   ",
        )


def test_wrong_format_or_extra_detail_is_rejected():
    broken = image_brief()
    broken["format"] = "Reel"
    with pytest.raises(ValueError):
        normalize_design_brief(broken, expected_post_number=1, expected_format="Image")

    broken = image_brief()
    broken["format_details"]["thumbnail_idea"] = "Extra"
    with pytest.raises(ValueError):
        normalize_design_brief(broken)


def test_display_sections_include_format_specific_fields():
    sections = dict(display_design_brief_sections(reel_brief()))
    assert sections["Main Headline"] == "Site Visit Checklist"
    assert sections["Scene Plan"][0] == "Hook at property entrance"
    assert "Thumbnail Idea" in sections


def test_design_status_constants_are_human_readable():
    assert DESIGN_STATUS_LOCKED.startswith("Locked")
    assert DESIGN_STATUS_NOT_GENERATED == "Not Generated"
    assert DESIGN_STATUS_BRIEF_READY == "Design Brief Ready"
