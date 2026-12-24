"""Dashboard 输入校验（review status whitelist, note length）。"""
from __future__ import annotations

from typing import Dict

from .view_models import (
    FEEDBACK_REASON_LABELS,
    FEEDBACK_TYPE_LABELS,
    PUBLIC_STATUS_LABELS,
    REVIEW_STATUS_LABELS,
)

REVIEW_STATUSES = set(REVIEW_STATUS_LABELS.keys())
PUBLIC_STATUSES = set(PUBLIC_STATUS_LABELS.keys())
FEEDBACK_TYPES = set(FEEDBACK_TYPE_LABELS.keys())
FEEDBACK_REASONS = set(FEEDBACK_REASON_LABELS.keys())
MAX_EDITOR_NOTE = 5000
MAX_SEARCH = 200


def normalize_status(value: str) -> str:
    return str(value or "").strip().upper()


def validate_review_input(status: str, editor_note: str) -> Dict[str, object]:
    status = normalize_status(status)
    if status not in REVIEW_STATUSES:
        raise ValueError("invalid review status")
    note = str(editor_note or "")
    if len(note) > MAX_EDITOR_NOTE:
        raise ValueError("editor note too long")
    return {"review_status": status, "editor_note": note}


def validate_disclosure_input(public_status: str, public_evidence_note: str) -> Dict[str, str]:
    status = normalize_status(public_status)
    if status not in PUBLIC_STATUSES:
        raise ValueError("invalid public status")
    note = str(public_evidence_note or "")
    if len(note) > MAX_EDITOR_NOTE:
        raise ValueError("public evidence note too long")
    return {"public_status": status, "public_evidence_note": note}


def validate_feedback_input(reason_tag: str, editor_note: str = "",
                            feedback_type: str = "") -> Dict[str, str]:
    reason = normalize_status(reason_tag)
    if reason and reason not in FEEDBACK_REASONS:
        raise ValueError("invalid feedback reason")
    ftype = normalize_status(feedback_type)
    if ftype and ftype not in FEEDBACK_TYPES:
        raise ValueError("invalid feedback type")
    note = str(editor_note or "")
    if len(note) > MAX_EDITOR_NOTE:
        raise ValueError("editor note too long")
    return {"reason_tag": reason, "editor_note": note, "feedback_type": ftype}


def normalize_search(q: str) -> str:
    return (str(q or "").strip())[:MAX_SEARCH]
