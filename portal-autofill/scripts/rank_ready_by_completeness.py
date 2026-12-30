"""Rank the rows portal-autofill would post (preview JSON) that passed the strict
audit and are not yet on the site (pick JSON), by completeness:
d = Deskripsi Pekerjaan / Tugas Utama, b = Benefit, l = Lokasi / Penempatan,
p = Persyaratan.  A missing block prints as '-'.  Order: d > b > l > p.

    python ready_list.py <preview.json> <pick.json> <out.tsv> <out.md>
"""
import json, re, sys, collections

HEAD = ("Benefit", "Deskripsi Pekerjaan / Tugas Utama", "Berkas", "Lokasi / Penempatan",
        "Informasi Tambahan", "Contact Person")


def items(desc, h):  # same reading as scripts/strict_audit.py
    lines = (desc or "").splitlines()
    try:
        i = lines.index(h) + 1
    except ValueError:
        return []
    out = []
    for l in lines[i:]:
        s = l.strip()
        if s in HEAD:
            break
        if s and s != "-":
            out.append(s)
    return out


def shortcode(url):
    m = re.search(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else url


#: A "duty" line that is really a heading, a slogan or a share-this CTA. Short
#: lines only: "Siap menginap ... jika dibutuhkan" is a real duty.
JUNK = re.compile(r"^(loker|lowongan|info loker|open recruitment|we are hiring|dibutuhkan|segera|urgent|kualifikasi|persyaratan|syarat)\b"
                  r"|sekitarnya$|^\W*$|tag dan mention|baca (persyaratan|kualifikasi)|silahkan dibaca|info lowongan|lowongan ini|"
                  r"lowongan terbaru|peluang kerja yang|bersumber dari|berlaku sampai", re.I)
HEADING = re.compile(r"mencakup|semua posisi|berbagai posisi|khusus untuk|^(dibuka|dicari|dibutuhkan)\b|lowongan|sekitarnya|"
                     r"hari ini|terbaru|kualifikasi|syarat|requirement", re.I)


def junk_duties(desc):
    return [t for t in items(desc, "Deskripsi Pekerjaan / Tugas Utama")
            if JUNK.search(t) or (HEADING.search(t) and len(t.split()) <= 8)]


def flags(row):
    p = row["payload"]
    reqs = [x.strip() for x in (p.get("requirements") or "").splitlines() if x.strip() and x.strip() != "-"]
    duties = items(p.get("description"), "Deskripsi Pekerjaan / Tugas Utama")
    real = [t for t in duties if t not in junk_duties(p.get("description"))]
    return {
        "d": bool(real),
        "b": bool(items(p.get("description"), "Benefit")),
        "l": bool(items(p.get("description"), "Lokasi / Penempatan")),
        "p": bool(reqs),
    }


def code(f):
    return "".join(k if f[k] else "-" for k in "dblp")


def main():
    preview, pick, out_tsv, out_md = sys.argv[1:5]
    prev = json.load(open(preview, encoding="utf-8"))
    chosen = json.load(open(pick, encoding="utf-8"))
    try:
        ref = json.load(open("data/portal-reference.json", encoding="utf-8"))
        prov_name = {v: k.title() for k, v in (ref.get("provinces") or {}).items()}
    except OSError:
        prov_name = {}
    keys = {(shortcode(c["source_url"]), (c["title"] or "").strip().lower()) for c in chosen}
    rows = []
    for r in prev["ready"]:
        k = (shortcode(r["post_url"]), (r["title"] or "").strip().lower())
        if k not in keys:
            continue
        f = flags(r)
        p = r["payload"]
        rows.append({
            "title": r["title"], "company_name": p.get("company_name"), "province": prov_name.get(str(p.get("province_id")), p.get("province_id")),
            "phone": p.get("pic_whatsapp"), "posted": r.get("posted") or p.get("posted_at") or "",
            "source_url": r["post_url"], "flags": f, "code": code(f), "category": p.get("category_id"),
            "note": ("tugas berisi baris bukan tugas: " + " / ".join(junk_duties(p.get("description")))[:120]) if junk_duties(p.get("description")) else "",
        })
    assert len(rows) == len(keys), f"pick rows {len(keys)} vs matched {len(rows)}"
    rows.sort(key=lambda r: (tuple(0 if r["flags"][k] else 1 for k in "dblp"), (r["company_name"] or ""), (r["title"] or "")))
    dist = collections.Counter(r["code"] for r in rows)
    with open(out_tsv, "w", encoding="utf-8") as fh:
        fh.write("no\tkelengkapan\tjudul\tperusahaan\tprovinsi_id\tno_wa\tsumber\tcatatan\n")
        for i, r in enumerate(rows, 1):
            fh.write(f"{i}\t{r['code']}\t{r['title']}\t{r['company_name']}\t{r['province']}\t{r['phone']}\t{r['source_url']}\t{r['note']}\n")
    with open(out_md, "w", encoding="utf-8") as fh:
        fh.write(f"Total {len(rows)} lowongan siap upload (lolos strict audit, belum ada di portal.example). "
                 "Urutan: d=deskripsi/tugas, b=benefit, l=lokasi, p=persyaratan; '-' = tidak ada.\n")
        fh.write("Sebaran: " + ", ".join(f"{k} {v}" for k, v in sorted(dist.items(), key=lambda kv: kv[0].replace('-', '~'))) + "\n\n")
        fh.write(f"Baris dengan catatan: {sum(1 for r in rows if r['note'])} (blok tugas memuat baris yang bukan tugas; hapus baris itu sebelum submit).\n\n")
        fh.write("| # | dblp | Judul | Perusahaan | Prov | WA | Sumber | Catatan |\n|---|---|---|---|---|---|---|---|\n")
        for i, r in enumerate(rows, 1):
            fh.write(f"| {i} | {r['code']} | {r['title']} | {r['company_name']} | {r['province']} | {r['phone']} | {r['source_url']} | {r['note']} |\n")
    print(len(rows), "rows;", dict(sorted(dist.items())), "| with note:", sum(1 for r in rows if r["note"]))


if __name__ == "__main__":
    main()
