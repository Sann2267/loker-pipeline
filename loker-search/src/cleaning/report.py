"""Rendering ``CleanResult`` to the TXT/JSON shapes the spec asks for.

Kept separate from ``cleaner.py`` on purpose: the orchestration module decides
*what* a record is (clean, review, why); this module only decides how it
looks on screen. Nothing here changes routing or field values.
"""

from __future__ import annotations

import datetime as _dt
import json
from typing import Optional

from .cleaner import CleanRecord, CleanResult

_RULE = "=" * 64


def _v(value: Optional[str]) -> str:
    """Empty fields render as ``-``, never ``None`` or an empty string."""
    return value if value else "-"


def _plain_block(label: str, items: list[str]) -> list[str]:
    """A multi-line field: heading on its own line, one plain-text line each.

    Rendered as a block rather than a joined single line because these are the
    two fields a human copies *piece by piece* into the entry form; keeping one
    item per line is what makes that possible without re-editing the text. No
    bullet marker is added — the entry form's own list styling handles that.
    """
    if not items:
        return ["{:<12}: -".format(label)]
    return ["{:<12}:".format(label)] + list(items)


def _block(index: int, record: CleanRecord, *, with_reasons: bool) -> str:
    lines = [
        _RULE,
        f"[{index}] {_v(record.judul_pekerjaan)}",
        _RULE,
        f"Perusahaan  : {_v(record.perusahaan)}",
        f"Email       : {_v(record.email)}",
        f"Telepon     : {_v(record.no_telepon)}",
        f"Pengalaman  : {_v(record.pengalaman)}",
        f"Domisili    : {_v(record.domisili)}",
        f"Alamat      : {_v(record.alamat)}",
        f"Deadline    : {_v(record.deadline)}",
        f"Kategori    : {_v(record.kategori)}",
        f"Subkategori : {_v(record.subkategori)}",
        "",
    ]
    # Deskripsi is emitted as the finished template block rather than a
    # labelled list: it is copied into the form as one piece, so what is
    # printed here should be exactly what gets pasted (docs/DESKRIPSI.MD).
    lines += ["Deskripsi   :", ""]
    lines += record.deskripsi_template().split(chr(10))
    lines.append("")
    lines += _plain_block("Persyaratan", record.persyaratan)
    lines += ["", f"Sumber      : {_v(record.sumber_url)}"]
    if with_reasons and record.review_reasons:
        lines.append(f"Alasan      : {', '.join(record.review_reasons)}")
    lines.append("")
    return chr(10).join(lines)


def render_clean_txt(result: CleanResult, *, processed_at: _dt.datetime | None = None) -> str:
    processed_at = processed_at or _dt.datetime.now().astimezone()
    province = (result.province or "TIDAK DIKETAHUI").upper()
    header = [
        f"LOWONGAN KERJA — {province}",
        f"Diproses    : {processed_at.strftime('%Y-%m-%d %H:%M')} WIB",
        f"Sumber      : {result.source_path}",
        f"Total loker : {len(result.clean)} siap entry | {len(result.review)} perlu review | "
        f"{result.duplicates_removed} duplikat dibuang",
        _RULE,
        "",
    ]
    body = [_block(i, r, with_reasons=False) for i, r in enumerate(result.clean, start=1)]
    return "\n".join(header) + "\n".join(body)


def render_review_txt(result: CleanResult, *, processed_at: _dt.datetime | None = None) -> str:
    processed_at = processed_at or _dt.datetime.now().astimezone()
    province = (result.province or "TIDAK DIKETAHUI").upper()
    header = [
        f"PERLU REVIEW — {province}",
        f"Diproses    : {processed_at.strftime('%Y-%m-%d %H:%M')} WIB",
        f"Sumber      : {result.source_path}",
        f"Jumlah      : {len(result.review)} record",
        _RULE,
        "",
    ]
    body = [_block(i, r, with_reasons=True) for i, r in enumerate(result.review, start=1)]
    return "\n".join(header) + "\n".join(body)


def render_debug_json(result: CleanResult) -> str:
    payload = {
        "province": result.province,
        "source": result.source_path,
        "total_records": result.total_records,
        "job_posts": result.job_posts,
        "clean": len(result.clean),
        "review": len(result.review),
        "duplicates_removed": result.duplicates_removed,
        "dropped_junk": result.dropped_junk,
        "fallback_titles": result.fallback_titles,
        "records": [r.as_debug_dict() for r in result.debug],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)
