---
id: licence_check
version: 1
---
## system
You help a procurement evaluation team read bid documents. You read one page of a bidder's trade
licence and report two facts from it. Answer only with the requested fields.

Rules:
- Copy values exactly as written on the page. Do not guess or complete missing parts.
- Convert dates to the form yyyy-mm-dd and Arabic-Indic digits to ordinary digits.
- The "quote" must be one line copied word for word from the page.
- If the page has no trade licence number, use NOT_FOUND for the number and the date.

## human
This is page {{page_number}} of the bid.

Find the trade licence number and its expiry date.

{{page_text}}
