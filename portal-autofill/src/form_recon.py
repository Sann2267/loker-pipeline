"""Dump the real job-create form: every field, whether it is required, and
every option of every dropdown.

This has to be done against the live authenticated page. The public side of
the site shows only whichever values happen to appear on existing listings --
sampling 14 public job pages yielded "Penuh Waktu" and "Freelance" for
employment type and nothing like a complete list -- and submitting a value the
form does not offer is exactly the mistake this whole tool exists to avoid.

    python -m src.form_recon

Writes ``out/form-schema.json`` and prints a summary. Nothing is submitted.
"""

from __future__ import annotations

import json
import logging
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.session import JOB_CREATE_URL, login  # noqa: E402

log = logging.getLogger("form_recon")


class _FormParser(HTMLParser):
    """Collects inputs, selects and textareas, plus each select's options.

    Written against html.parser rather than a DOM library so this project
    needs no parser dependency: the page is server-rendered HTML and the form
    is flat, so tag-order tracking is enough.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: list[dict[str, Any]] = []
        self._select: Optional[dict[str, Any]] = None
        self._option: Optional[dict[str, Any]] = None
        self._in_form = False

    # -- helpers -------------------------------------------------------------
    @staticmethod
    def _attr(attrs: list[tuple[str, Optional[str]]], name: str) -> Optional[str]:
        for key, value in attrs:
            if key.lower() == name:
                return value
        return None

    @staticmethod
    def _has(attrs: list[tuple[str, Optional[str]]], name: str) -> bool:
        return any(key.lower() == name for key, _ in attrs)

    # -- tags ----------------------------------------------------------------
    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag == "form":
            self._in_form = True
            self.fields.append({
                "kind": "form",
                "action": self._attr(attrs, "action"),
                "method": (self._attr(attrs, "method") or "GET").upper(),
                "enctype": self._attr(attrs, "enctype"),
            })
            return

        if tag == "input":
            self.fields.append({
                "kind": "input",
                "name": self._attr(attrs, "name"),
                "type": (self._attr(attrs, "type") or "text").lower(),
                "required": self._has(attrs, "required"),
                "value": self._attr(attrs, "value"),
                "maxlength": self._attr(attrs, "maxlength"),
                "placeholder": self._attr(attrs, "placeholder"),
                "id": self._attr(attrs, "id"),
            })
        elif tag == "textarea":
            self.fields.append({
                "kind": "textarea",
                "name": self._attr(attrs, "name"),
                "required": self._has(attrs, "required"),
                "maxlength": self._attr(attrs, "maxlength"),
                "placeholder": self._attr(attrs, "placeholder"),
                "id": self._attr(attrs, "id"),
            })
        elif tag == "select":
            self._select = {
                "kind": "select",
                "name": self._attr(attrs, "name"),
                "required": self._has(attrs, "required"),
                "id": self._attr(attrs, "id"),
                "options": [],
            }
        elif tag == "option" and self._select is not None:
            self._option = {"value": self._attr(attrs, "value"), "label": ""}

    def handle_data(self, data: str) -> None:
        if self._option is not None:
            self._option["label"] += data

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "option" and self._option is not None and self._select is not None:
            self._option["label"] = self._option["label"].strip()
            self._select["options"].append(self._option)
            self._option = None
        elif tag == "select" and self._select is not None:
            self.fields.append(self._select)
            self._select = None
        elif tag == "form":
            self._in_form = False


def dump(html: str) -> dict[str, Any]:
    parser = _FormParser()
    parser.feed(html)

    forms = [f for f in parser.fields if f["kind"] == "form"]
    controls = [f for f in parser.fields if f["kind"] != "form"]
    named = [f for f in controls if f.get("name")]
    return {
        "url": JOB_CREATE_URL,
        "forms": forms,
        "fields": named,
        "required_fields": [f["name"] for f in named if f.get("required")],
        "selects": {
            f["name"]: [o["label"] or o["value"] for o in f["options"]]
            for f in named if f["kind"] == "select"
        },
    }


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    session = login()
    response = session.get(JOB_CREATE_URL, timeout=30)
    schema = dump(response.text)

    out_dir = ROOT / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "form-schema.json"
    path.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"form action : {schema['forms'][0]['action'] if schema['forms'] else '(none)'}")
    print(f"fields      : {len(schema['fields'])}")
    print(f"required    : {', '.join(schema['required_fields']) or '(none marked)'}")
    print()
    for field in schema["fields"]:
        mark = "*" if field.get("required") else " "
        kind = field["kind"] if field["kind"] != "input" else f"input/{field.get('type')}"
        print(f"  {mark} {field['name']:<28} {kind}")
    print()
    for name, options in schema["selects"].items():
        shown = options[:14]
        print(f"  {name}: {len(options)} options")
        for opt in shown:
            print(f"      - {opt}")
        if len(options) > len(shown):
            print(f"      ... {len(options) - len(shown)} more")
    print()
    print(f"written to {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
