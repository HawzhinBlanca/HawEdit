"""Shared parser for V8 visual-interrupt card wire strings (``LIST:``, ``VS:``, ``|``, ``;;``)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

__all__ = ["ParsedCardWire", "format_card_cue_label", "format_card_for_post", "parse_card_wire"]


@dataclass(frozen=True, slots=True)
class ParsedCardWire:
    """Structured representation of a V8 visual-interrupt card wire string."""

    kind: Literal["checklist", "vs", "stat", "plain"]
    title: str
    items: tuple[str, ...]


def parse_card_wire(text_ckb: str) -> ParsedCardWire:
    """Parse ``LIST:``, ``VS:``, ``HERO | LABEL``, or plain interrupt text once."""
    stripped = text_ckb.strip()
    if stripped.startswith("LIST:"):
        rest = stripped[5:]
        head, body = rest.split("|", 1) if "|" in rest else ("", rest)
        title = " ".join(head.replace(";;", " ").split()) or "خاڵە گرنگەکان"
        items = tuple(it.strip() for it in body.split(";;") if it.strip())[:3]
        if items:
            return ParsedCardWire(kind="checklist", title=title, items=items)
        return ParsedCardWire(kind="plain", title=title, items=())
    if stripped.startswith("VS:"):
        rest = stripped[3:]
        head, body = rest.split("|", 1) if "|" in rest else ("", rest)
        title = " ".join(head.replace(";;", " ").split()) or "بەراورد"
        items = tuple(it.strip() for it in body.split(";;") if it.strip())[:2]
        if items:
            return ParsedCardWire(kind="vs", title=title, items=items)
        return ParsedCardWire(kind="plain", title=title, items=())
    if "|" in stripped:
        hero_raw, label_raw = (part.strip() for part in stripped.split("|", 1))
        hero_clean = " ".join(hero_raw.replace(";;", " ").split())
        items = tuple(p.strip() for p in label_raw.split(";;") if p.strip())[:3]
        if hero_clean:
            if items:
                return ParsedCardWire(kind="stat", title=hero_clean, items=items)
            return ParsedCardWire(kind="plain", title=hero_clean, items=())
        if items:
            return ParsedCardWire(kind="plain", title="", items=items)
        return ParsedCardWire(kind="plain", title="", items=())
    if ";;" in stripped:
        items = tuple(p.strip() for p in stripped.split(";;") if p.strip())[:3]
        return ParsedCardWire(kind="plain", title="", items=items)
    return ParsedCardWire(kind="plain", title=stripped, items=())


def format_card_for_post(text_ckb: str) -> str:
    """Format a visual-interrupt card wire string as clean human Kurdish for social captions."""
    card = parse_card_wire(text_ckb)
    joined_items = " • ".join(card.items)
    if card.kind in ("checklist", "vs"):
        if joined_items and card.title:
            return f"{card.title} — {joined_items}"
        return joined_items or card.title
    if card.kind == "stat":
        if joined_items and any(ch.isdecimal() for ch in card.title):
            return f"{card.title} — {joined_items}"
        return joined_items or card.title
    return joined_items or card.title


def format_card_cue_label(text_ckb: str) -> str:
    """Format a compact cue button label for review HTML without leaking protocol prefixes."""
    card = parse_card_wire(text_ckb)
    if card.kind == "checklist":
        return f"✓ {card.title}"
    if card.kind == "vs":
        return f"VS · {card.title}"
    return card.title or (" · ".join(card.items) if card.items else "Card")
