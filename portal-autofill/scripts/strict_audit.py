"""Strict cleanliness audit of a portal-autofill preview JSON.

    python scripts/strict_audit.py out/preview-X.json [--pick N --out pick.json]

Run from the portal-autofill directory (the out/ paths are relative to it).

"Benar-benar bersih" = all of these hold:
  phone     a valid Indonesian mobile in pic_whatsapp
  title     names a role (not a generic word, an attribute, a heading, a sentence)
  company   a usable, specific employer name (not a heading/slogan, not a bare generic word)
  duties    empty is fine; when present: own to this role, actions not traits/hours/debris
  reqs      non-empty, no CTA/heading/numbering residue
  lokasi    every line passes the placement taxonomy (config/placement.json)
E-mail and PIC name are optional (portal fills them in).
"""
import json, re, sys, collections
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent / "loker-search"))  # both imports below are loker-search's src
from src.cleaning.fields import is_usable_company_name  # loker-search
from src.cleaning.main import build_resources
from src.cleaning.phone import normalize_phone
from src.cleaning.placement import PlacementMatcher

#: What may stand under Lokasi / Penempatan -- the cleaning stage's own
#: taxonomy, so the audit and the cleaner never disagree.
PLACEMENT = PlacementMatcher.load(
    ROOT.parent / "loker-search" / "config" / "placement.json",
    places=build_resources(ROOT.parent / "loker-search" / "config").location_display_names,
)

HEAD = ("Benefit", "Deskripsi Pekerjaan / Tugas Utama", "Berkas", "Lokasi / Penempatan", "Informasi Tambahan", "Contact Person")
GENERIC = {"toko", "klinik", "kios", "warung", "cafe", "kafe", "resto", "restoran", "hotel", "salon", "bengkel", "apotek",
           "cv", "pt", "ud", "pd", "group", "grup", "indonesia", "official", "store", "shop", "id", "co", "tbk",
           "bimbingan", "belajar", "bimbel", "sekolah", "yayasan", "pendidikan", "rumah", "makan", "kedai", "outlet",
           "cabang", "perusahaan", "kantor", "pabrik", "gudang", "laundry", "barbershop", "spa", "coffee", "kopi",
           "donat", "roti", "kue", "bakery", "massage", "reflexology", "reflexologi", "studio", "hewan", "pet", "care",
           "motor", "mobil", "cell", "ponsel", "minimarket", "swalayan", "grosir", "distributor", "agen", "express",
           "cargo", "logistik", "travel", "tour", "homestay", "villa", "kos", "kost", "optik", "foto", "print",
           "printing", "digital", "media", "konveksi", "garment", "catering", "frozen", "food", "snack", "seafood",
           "bakso", "mie", "ayam", "sate", "nasi", "jus", "teh", "boba", "family", "karaoke", "gym", "fitness",
           "properti", "property", "jaya", "abadi", "sejahtera", "mandiri", "makmur", "sukses", "baru", "lama",
           "the", "and", "of", "de", "la", "le", "el"}
REQ = re.compile(r"^(pria|wanita|perempuan|laki|usia|umur|max|maks|pendidikan|minimal|min\.?|maksimal|maks\.?|lulusan|jujur|ramah|"
                 r"teliti|disiplin|cekatan|bersih|rapi|sopan|mampu|menguasai|memahami|memiliki|mempunyai|bisa|dapat|terbiasa|"
                 r"berpengalaman|pengalaman|siap|bersedia|job qualification|belum menikah|single|domisili|tidak sedang|"
                 r"berpenampilan|komunikatif|fresh graduate|sehat jasmani|good looking|tinggi badan|attitude|diutamakan)\b", re.I)
TIME = re.compile(r"^\(?\d{1,2}[.:]\d{2}\s*[-–]|^senin\s*[-–]|^\d{1,2}[.:]\d{2}\s*(wib|wita|wit)?$|^(shift|jam kerja)\b", re.I)
CTA = re.compile(r"lamar sekarang|kirim(kan)? (cv|lamaran)|hubungi|whatsapp|wa\b|klik|link di bio|daftar sekarang|"
                 r"bagikan|share|follow|waspada penipuan|tidak dipungut|let.s be part|currently|hiring|<24|"
                 r"^(buat|untuk) kamu|^kamu yang|^yuk\b|^ayo\b|^gabung|^bergabung|^join|^segera|^tunggu apa", re.I)
HEADWORD = re.compile(r"^(kualifikasi|persyaratan|syarat|requirements?|benefit|fasilitas|tugas|job ?desc)\b\s*:?\s*$", re.I)
NUMBERING = re.compile(r"^\s*(\d{1,2}[.)]|[a-z][.)])\s+")
DEBRIS = re.compile(r"\b[A-Za-z]*\d+[A-Za-z]+\b|\b[A-Z]{1,2}\b\s*/|\bmenarik\b$", re.I)

# A title is free-form as long as it says what the job is: "Produksi",
# "Crew", "Kitchen" do (the user's call, 2026-09-10). What does not: a word
# that only means "employee" ("Karyawan", "Staff", "Pekerja"), that word plus
# an attribute ("Karyawan Perempuan"), or a heading fragment ("Bagian
# Mencakup Semua", "Khusus untuk Masak").
EMPLOYEE_WORDS = {"karyawan", "karyawati", "pekerja", "pegawai", "staff", "staf", "tenaga", "kerja", "sdm",
                  "anggota", "member", "posisi", "lowongan", "dibutuhkan", "urgent", "kandidat", "pelamar", "talent"}
ATTR_WORDS = {"perempuan", "wanita", "pria", "laki", "laki-laki", "cewek", "cowok", "muslim", "muslimah", "baru",
              "berpengalaman", "fresh", "graduate", "lulusan", "usia", "tahun", "thn", "dan", "atau", "/", "&",
              "fulltime", "parttime", "full", "part", "time", "shift"}
HEADING_TITLE = re.compile(r"mencakup|semua posisi|all position|berbagai posisi|khusus untuk|dan lain|\bdll\b|segera|"
                           r"dibuka|dicari|lowongan|dibutuhkan|sekitarnya|hari ini|terbaru|kualifikasi|syarat|requirement", re.I)


def title_ok(title):
    raw = re.sub(r"\s+", " ", title or "").strip(" -:.,")
    t = re.sub(r"\((?:kode|code)[^)]*\)", " ", raw, flags=re.I)   # "(Kode: CA-04)"
    bare = re.sub(r"\([^)]*\)", " ", t)                           # "(Perempuan)", "(Kudus)"
    if len(re.sub(r"[^A-Za-z]", "", bare)) >= 3:
        t = bare                                                   # keep "Md (Merchandiser)" whole
    t = re.sub(r"\s+", " ", t).strip(" -:.,")
    words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z.&'/-]*", t)]
    if not words or not any(len(w) >= 3 for w in words) or len(words) > 7:
        return False
    if HEADING_TITLE.search(t) or re.match(r"^(di|untuk)\b", t, re.I):
        return False
    rest = [w for w in words if w not in EMPLOYEE_WORDS]
    if not rest or all(w.strip(".") in ATTR_WORDS for w in rest):
        return False
    return True


def items(desc, h):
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


def _location_words():
    """Province/city/regency names from loker-search: "Laundry Semarang" and
    "Cafe Jogja" are a kind of business plus a place, not an employer."""
    try:
        from src.cleaning.main import build_resources
        names = build_resources(ROOT.parent / "loker-search" / "config").location_names
        out = set()
        for n in names:
            for w in re.findall(r"[A-Za-z]+", str(n)):
                if len(w) >= 4:
                    out.add(w.lower())
        return out
    except Exception:
        return set()


from pathlib import Path
LOCATION_WORDS = _location_words()
LOCATION_WORDS |= {"jogja", "yogya", "jakarta", "jabodetabek", "jateng", "jatim", "jabar", "sumut", "sumsel", "kalbar",
                   "kaltim", "kalsel", "sulsel", "sulut", "bali", "lombok", "batam", "medan", "bandung", "surabaya",
                   "semarang", "malang", "solo", "bekasi", "tangerang", "depok", "bogor", "makassar", "manado",
                   "palembang", "pekanbaru", "padang", "banjarmasin", "balikpapan", "samarinda", "pontianak",
                   "denpasar", "mataram", "kupang", "jayapura", "ambon", "kendari", "palu", "gorontalo", "jambi",
                   "bengkulu", "lampung", "serang", "cilegon", "cirebon", "tegal", "purwokerto", "kediri", "jember",
                   "sidoarjo", "gresik", "mojokerto", "madiun", "blitar", "banyuwangi", "pasuruan", "probolinggo",
                   "indonesia", "nusantara", "pusat", "timur", "barat", "utara", "selatan", "tengah", "raya", "kota"}


PREFIXES = ("pt", "cv", "ud", "pd", "yayasan", "koperasi", "klinik", "rs", "rsu", "rsia", "sd", "smp", "sma", "smk",
            "tk", "paud", "mts", "man", "sppg")
HONORIFICS = {"mr", "mrs", "ms", "bu", "ibu", "pak", "bapak", "mbak", "mas", "kang", "bang", "om", "tante", "cak",
              "ning", "uda", "uni", "teteh", "aa", "bung", "kak", "dr", "drg", "hj", "h"}


def _specific(token):
    """A token that can only be one business: a word of four or more letters
    that is not a kind of business or a place, or an acronym ("SPX", "HM",
    "RnB", "DKB")."""
    core = token.strip(".'&-")
    if not core:
        return False
    if core.lower() in GENERIC or core.lower() in LOCATION_WORDS:
        return False
    if len(core) >= 4:
        return True
    return sum(ch.isupper() for ch in core) >= 2          # acronym


#: The model explaining itself instead of naming the employer: "Villa
#: (implied, as no specific company name is mentioned)" went through as a
#: company on 2026-09-15. A flyer never writes any of this, and an
#: unclosed bracket is the same sentence cut short.
NARRATION = re.compile(
    r"\b(?:implied|implicit|inferred|assumed|unknown|unspecified|"
    r"not\s+(?:mentioned|specified|stated|given)|"
    r"tidak\s+(?:disebut(?:kan)?|ada|diketahui)|n/a|null|none)\b|"
    r"\((?![^)]*\))",
    re.I,
)


def company_ok(name):
    """Strict (the user's call, 2026-09-10): a name has to be an identity.

    Accepted: a legal/institutional prefix ("CV Dwi Sejahtera", "Yayasan
    ..."), an honorific brand ("Mr. Tea", "Bu Dewi"), two or more specific
    tokens, one distinctive word of five or more letters ("Eiger"), or a
    kind-of-business word plus a proper name ("Toko Dewi", "Bakery O'Bee").
    Refused: only kind-of-business / place / filler words ("Spa &CAFE",
    "Laundry Semarang", "Toko Donat", "Bimbingan Belajar", "Jember Pet
    Care"), or a lone short token ("HM Store", "Mo Laundry").
    """
    if not name or NARRATION.search(name) or not is_usable_company_name(name):
        return False
    words = re.findall(r"[A-Za-z][A-Za-z.&'-]*", name)
    if not words:
        return False
    low = [w.strip(".'&-").lower() for w in words]
    if low[0] in PREFIXES and any(len(w) >= 3 for w in low[1:]):
        return True
    if low[0] in HONORIFICS and len(low) >= 2:
        return True
    specific = [w for w in words if _specific(w)]
    filler = GENERIC | LOCATION_WORDS
    short = [w for w in low if w not in filler and 2 <= len(w) <= 3 and w not in HONORIFICS]
    has_generic = any(w in GENERIC for w in low)
    if len(specific) >= 2:
        return True
    if len(specific) == 1:
        core = specific[0].strip(".'&-")
        if len(core) >= 5:
            return True
        # "Toko Dewi", "SPX Express", "HM Store": a proper name or an acronym
        # next to a kind-of-business word is that business.
        return has_generic and (len(core) >= 4 or sum(ch.isupper() for ch in core) >= 2)
    # "Hai Kou Group": two short syllables make one name.
    return len(short) >= 2 and len("".join(short)) >= 5


def audit(ready):
    by_post = collections.defaultdict(list)
    for r in ready:
        by_post[r["post_url"]].append(r)
    shared = set()
    for rs in by_post.values():
        seen = {}
        for r in rs:
            k = " | ".join(items(r["payload"].get("description"), HEAD[1])).lower()
            if k and k in seen:
                shared.add(id(r)); shared.add(id(seen[k]))
            seen[k] = r
    verdicts = []
    for r in ready:
        p = r["payload"]; why = []
        if not normalize_phone(p.get("pic_whatsapp")):
            why.append("telepon")
        if not title_ok(r["title"]):
            why.append("judul:tidak jelas")
        if not company_ok(p.get("company_name")):
            why.append("perusahaan")
        tug = items(p.get("description"), HEAD[1])
        if not tug:
            why.append("tugas:kosong")
        else:
            if id(r) in shared: why.append("tugas:milik posisi lain")
            if any(TIME.match(x) for x in tug): why.append("tugas:jam kerja")
            reqlike = sum(bool(REQ.match(x)) for x in tug)
            if reqlike >= 2 or reqlike >= max(1, (len(tug) + 2) // 3): why.append("tugas:isinya syarat")
            if len(tug) == 1 and len(tug[0].split()) <= 3: why.append("tugas:terlalu tipis")
            if any(CTA.search(x) for x in tug): why.append("tugas:ajakan/CTA")
        reqs = [x.strip() for x in (p.get("requirements") or "").splitlines() if x.strip() and x.strip() != "-"]
        if not reqs:
            why.append("syarat:kosong")
        else:
            if any(CTA.search(x) for x in reqs): why.append("syarat:ajakan/CTA")
            if any(HEADWORD.match(x) for x in reqs): why.append("syarat:heading nyangkut")
            if any(len(x) > 200 for x in reqs): why.append("syarat:baris terlalu panjang")
        # The location block, judged by the same taxonomy the cleaning stage
        # uses (config/placement.json). Left out of this audit until
        # 2026-09-15, which is how "83% bersih" was reported while listings
        # carried "Hati-Hati Penipuan" and "image 2" under Lokasi.
        for line in items(p.get("description"), "Lokasi / Penempatan"):
            if not PLACEMENT.keeps(line):
                why.append("lokasi:bukan tempat")
                break
        ben = items(p.get("description"), "Benefit")
        if any(DEBRIS.search(x) and len(x.split()) <= 3 for x in ben): why.append("benefit:serpihan OCR")
        verdicts.append((r, why))
    return verdicts


def main():
    path = sys.argv[1]
    d = json.load(open(path, encoding="utf-8"))
    ready = d["ready"]
    verdicts = audit(ready)
    clean = [r for r, why in verdicts if not why]
    # "tugas:kosong" is a flyer that lists no duties, not a dirty one: the
    # live listing simply omits the section. Reported as its own tier.
    clean_no_duties = [r for r, why in verdicts if why == ["tugas:kosong"]]
    reasons = collections.Counter(w.split(":")[0] if ":" in w else w for _, why in verdicts for w in why if w != "tugas:kosong")
    detail = collections.Counter(w for _, why in verdicts for w in why)
    print(f"ready rows                    : {len(ready)}")
    print(f"bersih & lengkap (ada tugas)  : {len(clean)} ({100*len(clean)/max(1,len(ready)):.0f}%)")
    print(f"bersih, flyer tanpa tugas     : {len(clean_no_duties)} ({100*len(clean_no_duties)/max(1,len(ready)):.0f}%)")
    print(f"masih ada cacat               : {len(ready)-len(clean)-len(clean_no_duties)} ({100*(len(ready)-len(clean)-len(clean_no_duties))/max(1,len(ready)):.0f}%)")
    print("gagal per kriteria (satu baris bisa gagal beberapa):")
    for k, v in reasons.most_common(): print(f"   {k:<12} {v}")
    print("rincian:")
    for k, v in detail.most_common(): print(f"   {v:>4}  {k}")
    if "--pick" in sys.argv:
        n = int(sys.argv[sys.argv.index("--pick") + 1])
        out = sys.argv[sys.argv.index("--out") + 1]
        sc = re.compile(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
        posted = set()
        for f in ("out/posted-on-site.json", "out/submitted.json"):
            try:
                for row in json.load(open(f, encoding="utf-8")):
                    m = sc.search(row.get("source_url") or "")
                    if m: posted.add(m.group(1))
            except OSError:
                pass
        # Shortcode-level dedup: a re-cleaned title differs from the posted one.
        def nz(t): return set(re.findall(r"[a-z0-9]+", (t or "").lower())) - {"kode", "staff", "staf"}
        posted_ct = []
        for f in ("out/posted-on-site.json", "out/submitted.json"):
            try:
                for row in json.load(open(f, encoding="utf-8")):
                    posted_ct.append((nz(row.get("company_name")), nz(row.get("title"))))
            except OSError:
                pass
        def already_on_site(r):
            co, ti = nz(r["payload"].get("company_name")), nz(r["title"])
            for pco, pti in posted_ct:
                if co and pco and (co <= pco or pco <= co) and ti and pti and len(ti & pti) / max(len(ti), len(pti)) >= 0.6:
                    return True
            return False
        def unposted(rows):
            return [r for r in rows if not (sc.search(r["post_url"]) and sc.search(r["post_url"]).group(1) in posted)
                    and not already_on_site(r)]
        # Rows the flyer lists without duties are eligible too: the live
        # listing simply omits that section.
        pool = unposted(clean) + unposted(clean_no_duties)
        ranked = sorted(pool, key=lambda r: (-r["score"], r["title"]))
        seen_duties, seen_role, per_post, chosen = set(), set(), collections.Counter(), []
        for r in ranked:
            key = " | ".join(items(r["payload"].get("description"), HEAD[1])).lower()
            role = (frozenset(nz(r["payload"].get("company_name"))), frozenset(nz(r["title"])))
            if (key and key in seen_duties) or role in seen_role or per_post[r["post_url"]] >= 8:
                continue           # same vacancy reposted elsewhere / one flyer flooding the batch
            if key: seen_duties.add(key)
            seen_role.add(role); per_post[r["post_url"]] += 1
            chosen.append(r)
            if len(chosen) >= n:
                break
        json.dump([{"source_url": r["post_url"], "title": r["title"]} for r in chosen], open(out, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        print(f"\npick {len(chosen)} -> {out}  (dengan tugas: {sum(1 for r in chosen if items(r['payload'].get('description'), HEAD[1]))})")
        tsv = out.rsplit(".", 1)[0] + ".tsv"
        with open(tsv, "w", encoding="utf-8") as fh:
            for i, r in enumerate(chosen, 1):
                p = r["payload"]
                tug = " / ".join(items(p.get("description"), HEAD[1]))[:110]
                req = " / ".join(x for x in (p.get("requirements") or "").splitlines() if x.strip())[:90]
                fh.write(f"{i}\t{r['title']}\t{p.get('company_name')}\tprov{p.get('province_id')}\t{r['post_url'][-12:-1]}\t{tug}\t{req}\n")
        print("daftar untuk dipindai:", tsv)


if __name__ == "__main__":
    main()
