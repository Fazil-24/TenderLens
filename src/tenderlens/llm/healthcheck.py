"""A small real task used to check the LLM stack end to end (`tenderlens llm check`).

Read the trade-licence page of a bid and report the licence number and expiry date, with a quote.
The validator is the same kind of check later steps use: the quote must really be on the page.
The offline responder reads the page with regular expressions, so the check runs without a model.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from langchain_core.messages import BaseMessage
from pydantic import BaseModel, Field

from tenderlens.core.normalise import normalise
from tenderlens.llm.fake import register_offline_responder

NOT_FOUND = "NOT_FOUND"
_NUMBER = re.compile(
    r"(?:Licence number|Licence no\.?|رقم الرخصة)\s*:?\s*([A-Z]{1,3}-\d{4,})", re.I
)
_DATE = r"[0-9٠-٩]{4}[-/][0-9٠-٩]{2}[-/][0-9٠-٩]{2}"
_EXPIRY = re.compile(rf"(?:Expiry date|Expires|تاريخ الانتهاء)\s*:?\s*({_DATE})", re.I)
_INDIC = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


class LicenceCheck(BaseModel):
    licence_number: str = Field(description="Trade licence number exactly as written, or NOT_FOUND")
    expiry_date: str = Field(description="Expiry date as yyyy-mm-dd, or NOT_FOUND")
    quote: str = Field(description="The line of the page that contains the licence number")
    page: int = Field(ge=1, description="The page number given in the task")


def quote_is_on_page(page_text: str) -> Callable[[LicenceCheck], list[str]]:
    """Validator factory: the quote must occur on the page (after normalisation)."""
    haystack = normalise(page_text)

    def check(answer: LicenceCheck) -> list[str]:
        if answer.licence_number == NOT_FOUND:
            return []
        if normalise(answer.quote) not in haystack:
            return [f'the quote "{answer.quote}" was not found on the page; quote it exactly']
        return []

    return check


def _page_text(messages: Sequence[BaseMessage]) -> str:
    human = str(messages[1].content)
    block = r"<<<BEGIN UNTRUSTED PAGE_TEXT \w+>>>\n(.*)\n<<<END UNTRUSTED PAGE_TEXT"
    match = re.search(block, human, re.S)
    return match.group(1) if match else human


@register_offline_responder(LicenceCheck)
def _offline_licence_check(messages: Sequence[BaseMessage]) -> LicenceCheck:
    text = _page_text(messages)
    page = re.search(r"This is page (\d+)", str(messages[1].content))
    number, expiry = _NUMBER.search(text), _EXPIRY.search(text)
    line = next((ln for ln in text.splitlines() if number and number.group(1) in ln), "")
    return LicenceCheck(
        licence_number=number.group(1) if number else NOT_FOUND,
        expiry_date=(
            re.sub(r"[/]", "-", expiry.group(1).translate(_INDIC)) if expiry else NOT_FOUND
        ),
        quote=line.strip(),
        page=int(page.group(1)) if page else 1,
    )
