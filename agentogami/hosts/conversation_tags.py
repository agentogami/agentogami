"""The client's conversation tags, as the person edits them in Settings.

The list is the person's own setting (like the build audience, `WorkspaceStore.conversation_tags`): this module turns what
the Settings editor sends into the recorded list, and the build compiles the live tags into `AgentSpec.conversation_tags`
(`buildspec_destination.compile_typed_draft`). The live agent then picks at most one per answer on its signal line
(kernel/events/answer_signal.py), and runtime keeps only an id of this list.

- **An id never changes.** It is made by code from the label the first time (`billing`, or `tag_1` for a label without Latin
  letters) and kept through every rename, so what the agent wrote and what is counted stay one tag's.
- **A removed tag stays recorded, marked removed,** so a conversation tagged before still shows its name (labelled removed) and
  the id is never given to another tag; adding the same name again brings the same id back.
- **Suggestions are code, not a model:** a few common tags whose words appear in the agent's purpose line (`suggested`).

"when to use it" of at most 300), `agents/runtime.py` (at most 30 tags offered, written `name — meaning`), and its setup's
3–4 proposed tags. No code was copied.
"""
from __future__ import annotations

import re
from typing import Any

from agentogami.contracts import MAX_CONVERSATION_TAGS, ConversationTag, _deploy_details

__all__ = ["MAX_RECORDED_TAGS", "MAX_SUGGESTED", "TagsRefused", "live_tags", "merged", "suggested"]

# NET-NEW (docs/REFERENCE-PARAMETERS.md): live and removed tags one record keeps; removed ones are kept so an old conversation
# keeps its tag's name, and this bounds the record however often a person adds and removes tags
MAX_RECORDED_TAGS = 200
MAX_SUGGESTED = 4   # OBSERVED: pilot_client's setup proposes 3-4 tags
_WANTED_KEYS = {"id", "label", "meaning"}


class TagsRefused(ValueError):
    """A list the editor sent that cannot be the client's tag list; the message says why in plain words, never the value."""


def _slug(label: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", label.casefold()).strip("_")
    text = re.sub(r"^[0-9_]+", "", text)
    return text[:32].rstrip("_")


def _new_id(label: str, taken: set[str]) -> str:
    base = _slug(label)
    if not base:
        number = 1
        while f"tag_{number}" in taken:
            number += 1
        return f"tag_{number}"
    candidate, number = base, 2
    while candidate in taken:
        suffix = f"_{number}"
        candidate, number = base[:32 - len(suffix)] + suffix, number + 1
    return candidate


def merged(current: list[dict[str, Any]], wanted: list[Any]) -> list[dict[str, Any]]:
    """The recorded list after the editor's save: `wanted` in its order (each `{label, meaning?, id?}`: an id only for a tag
    already recorded), then every recorded tag left out, marked removed. Raises `TagsRefused`."""
    if not isinstance(wanted, list):
        raise TagsRefused("the tags are a list")
    recorded = {tag["id"]: tag for tag in current}
    removed_by_name = {tag["label"].strip().casefold(): tag["id"] for tag in current if tag["removed"]}
    taken = set(recorded)
    out: list[dict[str, Any]] = []
    names: set[str] = set()
    for item in wanted:
        if not isinstance(item, dict) or not set(item) <= _WANTED_KEYS or "label" not in item:
            raise TagsRefused("each tag has a name, and may have a meaning")
        label, meaning = item["label"], item.get("meaning", "")
        if not isinstance(label, str) or not isinstance(meaning, str) or ("id" in item and not isinstance(item["id"], str)):
            raise TagsRefused("a tag's name and meaning are text")
        label, meaning = label.strip(), meaning.strip()
        name = label.casefold()
        if name in names:
            raise TagsRefused("two tags have the same name")
        names.add(name)
        if "id" in item:
            if item["id"] not in recorded:
                raise TagsRefused("a tag names an id this list never gave")
            tag_id = item["id"]
        else:
            tag_id = removed_by_name.get(name) or _new_id(label, taken)
            taken.add(tag_id)
        try:
            checked = ConversationTag(id=tag_id, label=label, meaning=meaning)
        except ValueError:
            raise TagsRefused("a tag's name is one line of 1 to 60 characters, and its meaning one line of at most 300") from None
        if _deploy_details({"label": checked.label, "meaning": checked.meaning}):
            raise TagsRefused("a tag's name and meaning are plain words: no key, address or path")
        out.append({**checked.model_dump(mode="json"), "removed": False})
    if len(out) > MAX_CONVERSATION_TAGS:
        raise TagsRefused(f"an agent has at most {MAX_CONVERSATION_TAGS} tags")
    if len({tag["id"] for tag in out}) != len(out):
        raise TagsRefused("a tag is listed twice")
    kept = {tag["id"] for tag in out}
    out += [{**tag, "removed": True} for tag in current if tag["id"] not in kept]
    if len(out) > MAX_RECORDED_TAGS:
        raise TagsRefused("too many tags were added and removed; remove fewer at once")
    return out


def live_tags(record: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The tags the agent is built with: the recorded ones not removed, as `ConversationTag` dumps."""
    return [{"id": tag["id"], "label": tag["label"], "meaning": tag["meaning"]} for tag in record if not tag["removed"]]


# A few tags most customer agents use, offered when their words are in the purpose line (English word starts, or Persian text).
# (English words, Persian words, (label, meaning) in English, (label, meaning) in Persian)
_COMMON: tuple[tuple[str, tuple[str, ...], tuple[str, str], tuple[str, str]], ...] = (
    (r"order", ("سفارش",), ("Orders", "Where an order is, or a change to it"), ("سفارش‌ها", "وضعیت یک سفارش یا تغییر آن")),
    (r"deliver|ship|courier|parcel", ("ارسال", "تحویل", "پست"),
     ("Delivery", "When and how an order arrives"), ("ارسال", "زمان و روش رسیدن سفارش")),
    (r"refund|return", ("مرجوع", "بازگشت وجه", "استرداد"),
     ("Returns and refunds", "Sending something back or getting money back"), ("مرجوعی و بازگشت وجه", "پس فرستادن کالا یا پس گرفتن پول")),
    (r"pric|cost|discount", ("قیمت", "هزینه", "تخفیف"),
     ("Prices", "What something costs, a discount or a payment plan"), ("قیمت‌ها", "قیمت، تخفیف یا شرایط پرداخت")),
    (r"book|appointment|reserv", ("رزرو", "نوبت"),
     ("Bookings", "Making, moving or cancelling a booking"), ("رزرو و نوبت", "گرفتن، جابه‌جا کردن یا لغو نوبت")),
    (r"pay|invoice|bill", ("پرداخت", "فاکتور", "صورتحساب"),
     ("Payments", "An invoice, a payment or a charge"), ("پرداخت", "فاکتور، پرداخت یا برداشت از حساب")),
    (r"account|login|sign.?in|password", ("حساب کاربری", "ورود", "رمز"),
     ("Account and sign-in", "Signing in, a password or account details"), ("حساب کاربری", "ورود، رمز یا اطلاعات حساب")),
    (r"product|stock", ("محصول", "کالا", "موجودی"),
     ("Products", "What a product is or does, or whether it is in stock"), ("محصولات", "مشخصات یا موجودی یک کالا")),
    (r"complain", ("شکایت",), ("Complaints", "Someone unhappy with a product or the service"), ("شکایت", "ناراضی از کالا یا خدمات")),
)


def suggested(purpose: str | None, record: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Up to `MAX_SUGGESTED` common tags whose words appear in the purpose line, in its language (Persian when it is written in
    the Arabic script), leaving out names the list already has (live or removed). Code only: no model call."""
    if not purpose:
        return []
    persian = re.search("[؀-ۿ]", purpose) is not None
    lowered = purpose.casefold()
    have = {tag["label"].strip().casefold() for tag in record}
    out: list[dict[str, str]] = []
    for english, farsi, en, fa in _COMMON:
        found = (any(word in purpose for word in farsi) if persian
                 else re.search(r"\b(?:" + english + ")", lowered) is not None)
        label, meaning = fa if persian else en
        if found and label.casefold() not in have:
            out.append({"label": label, "meaning": meaning})
        if len(out) == MAX_SUGGESTED:
            break
    return out
