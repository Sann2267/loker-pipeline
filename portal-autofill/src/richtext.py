"""The markup portal's Deskripsi and Persyaratan editors expect.

Both fields are a contenteditable rich-text editor, not plain text. Posting
newline-separated text into them renders the whole thing as a single run-on
paragraph -- which is how the first batch of 30 came out.

The shape below is taken from a listing the operator corrected by hand, so it
matches what the editor itself produces rather than what looks reasonable:

    <b>WE ARE HIRING!</b><ul><li>Staff Promotion</li></ul><br>
    Benefit<ul><li>fee training</li><li>Disediakan Mess</li></ul><br>
    Contact Person<ul><li>08814153961</li></ul>

Empty sections are omitted rather than printed as "-". That is also what the
operator did by hand, and an empty bullet on a live listing reads as an
oversight rather than as "the flyer did not say".

Lives in its own module because both the submit path and the re-save path
need it, and importing one from the other is a cycle.
"""

from __future__ import annotations

import html
import re

#: The template's own headings, used to find where one section ends.
#:
#: The order is the render order, and it is the SAME list loker-search writes
#: in ``CleanRecord.deskripsi_template()``. Both ends have to agree: a heading
#: this tuple does not know is not treated as a boundary, so its items are
#: silently absorbed into the section above it.
#:
#: "Berkas" and "Informasi Tambahan" are omitted by the writer when empty, so
#: most listings still render the original five.
TEMPLATE_HEADINGS = (
    "WE ARE HIRING!",
    "Benefit",
    "Deskripsi Pekerjaan / Tugas Utama",
    "Berkas",
    "Lokasi / Penempatan",
    "Informasi Tambahan",
    "Contact Person",
)

#: Rendered under their own heading, in this order. "WE ARE HIRING!" is
#: handled separately because its content is the job title.
_BODY_HEADINGS = TEMPLATE_HEADINGS[1:]


def section_lines(description: str, heading: str) -> list[str]:
    """The items under one heading of the plain-text template."""
    lines = (description or "").splitlines()
    try:
        start = lines.index(heading) + 1
    except ValueError:
        return []
    out: list[str] = []
    for line in lines[start:]:
        stripped = line.strip()
        if stripped in TEMPLATE_HEADINGS:
            break
        if stripped and stripped != "-":
            out.append(stripped)
    return out


#: "1.Pendidikan minimal S1", "2) Jujur", "a. Wanita": the flyer's own
#: numbering, which the editor then renders inside its own bullets. Stripped
#: at the last step so every list the form receives is numbered once.
_LEADING_NUMBER = re.compile(r"^\s*(?:\d{1,2}[.)](?=\s|[A-Za-z])|[a-z][.)](?=\s))\s*")


def _ul(items: list[str]) -> str:
    cleaned = [_LEADING_NUMBER.sub("", i).strip() for i in items]
    return "<ul>" + "".join(f"<li>{html.escape(i)}</li>" for i in cleaned if i) + "</ul>"


def build_description_html(plain: str, title: str) -> str:
    """The five-section template as the editor's markup."""
    blocks = ["<b>WE ARE HIRING!</b>" + _ul([title])]
    for heading in _BODY_HEADINGS:
        items = section_lines(plain, heading)
        if items:
            blocks.append(html.escape(heading) + _ul(items))
    return "<br>".join(blocks)


def build_requirements_html(requirements: str) -> str:
    items = [line.strip() for line in (requirements or "").splitlines()
             if line.strip() and line.strip() != "-"]
    return _ul(items) if items else ""
