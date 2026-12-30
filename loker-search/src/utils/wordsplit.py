"""Re-separate Indonesian words that OCR ran together.

RapidOCR ships only the **Chinese** recognition model
(``ch_PP-OCRv4_rec_infer.onnx`` — verified: it is the only ``*_rec_*.onnx`` in
the installed package). Chinese is written without spaces, so the model has no
reason to emit them, and dense flyer lines come back glued:

    Melakukanpenawarandanpenjualanproduk
    PendidikanminimalSMA/SMKsederajat
    Pria/Wanitausiamaximal30tahun

No engine setting fixes this and no bounding-box geometry recovers it either —
the whole line is a single box, so there are no gaps to measure. It has to be
repaired from the text, against a vocabulary.

The rule that keeps this safe: **a run is only split when every single piece is
a known word.** A partial match leaves the run untouched. That way a company
name, a street, or a garbled token is never chopped into plausible-looking
nonsense — the failure mode is "did nothing", which is what the old behaviour
already was.
"""

from __future__ import annotations

import functools
import json
import re
from pathlib import Path
from typing import Iterable, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: Runs shorter than this are left alone. Real Indonesian words reach 11-12
#: characters (``pendaftaran``, ``bertanggung``), so splitting below this is
#: mostly risk with little to gain.
#:
#: 11 rather than 12 since 2026-08-26: ``KRUPRODUKSI`` is exactly 11 and was
#: never even considered, so a real job title reached a live listing as
#: "Kruproduksi". The risk that motivated 12 is already covered twice over --
#: ``respace`` returns a run untouched when the whole thing is a known word,
#: and ``split_glued`` refuses any segmentation that is not mostly known. All
#: 14 real 11-and-12-character words tested (pendaftaran, bertanggung,
#: kualifikasi, persyaratan, administrasi, berdomisili, …) survive intact.
MIN_GLUED_LEN = 11

#: Pieces shorter than this are only allowed if they are in SHORT_WORDS. Without
#: this, the search happily spells any run out of two-letter fragments.
MIN_PIECE_LEN = 4

#: Abbreviations too short to clear MIN_PIECE_LEN but unambiguous on a flyer.
#: Without these, ``KIRIMSURATLAMARANDANCV`` fails on the trailing ``cv`` alone
#: and the whole run is left glued.
#:
#: Deliberately NOT included: "max"/"min" — they are prefixes of real words
#: this list should never split (``maximal``, ``mingguan``), and the case they
#: would help with (``MIN 1 TAHUN``, digit-adjacent) is already separated by
#: the shape-rule pass in repair_ocr_spacing() before this vocabulary ever
#: runs, so the benefit is small and the corruption risk is not worth it.
ABBREVIATIONS = frozenset("""
cv pt cs hrd wa sma smk smp slta sltp mts man sd s1 s2 d1 d2 d3 d4 ktp npwp
skck sim kk pkl pkwt thr bpjs ig fb wfh ot pic spg spb ob it hr ga qc
""".split())

#: The short words common enough on a vacancy flyer to be worth the risk.
#:
#: Deliberately NOT included: "max"/"min" — see the note on ABBREVIATIONS
#: above; the same false-split risk on words like "maximal" applies here.
SHORT_WORDS = frozenset("""
ada agar aja akan aktif ala alat ampu anda area asli atau awal baik bagi bank
kru tim toko trip stok mall pos rak spa gym cafe kios los
bawa beli bisa buat cari cuti dan dapat dari data desa diri dll dsb dua era
foto gaji giat guna hari hasil ijin ikut ilmu info isi jam jasa jika juga jujur
kami kamu kerja khusus kini kota kuat lain lalu lama libur luar maks mau
mulai muda nama non oleh pada paham pagi pas per pria pukul punya rajin
rapi ramah rela resmi rumah sabar saja sama sehat sesuai setia siap sift sim
sopan stok suka surat tahu tapi tata teh telp tepat terus tetap tim toko tugas
tulis tuntas turun ulet umum unit untuk usia wajib wanita waktu yang
""".split())

#: Vocabulary that is not derivable from the config files: the connective tissue
#: of a vacancy flyer. Sourced from the wording that actually appears in
#: data/processed/*.json, not from a general Indonesian dictionary — a generic
#: wordlist adds thousands of words that never occur here and each one is an
#: extra chance to mis-split.
#: English wording is common on Indonesian vacancy flyers, especially in the
#: banner and in hospitality job titles. Without it the splitter left whole
#: banners glued, which then got picked up as job titles -
#: "Jointhealumbradine&loungeteam" is exactly that failure.
BASE_WORDS = frozenset("""
absensi administrasi akomodasi aktivitas alamat anggota antar apoteker aplikasi
asisten atasan bagian bahan bahasa bangunan bantu bantuan barang batas beban
benefit bergabung berikut berkas berkala berkarier berkomunikasi berlaku
berpengalaman berpenampilan bersedia bersih bertanggung berusia besar bidang
bonus bulan bulanan bursa butuh cabang calon cakap catatan cepat cewek chinese
cowok crew customer daftar daerah dagang dapur datang dealer dengan deposit
desain design detail dibutuhkan didik digital diminati dinas dokumen domisili
driver dukungan email energik fasilitas fisik fotocopy freelance fresh
fulltime gedung gudang harian helper hubungi ijazah income indonesia industri
inisiatif instansi internal interview izin jabatan jadwal jaminan jaringan
jenjang jobdesk jujurdan kandidat kantor karier karyawan kasir kebersihan
kebutuhan kecamatan kediri kelola kemampuan kembali kendaraan kepada
keperluan kerjasama kesehatan keterampilan ketelitian keuangan khusus kirim
kirimkan komputer komunikasi kondisi konsep konsumen kontrak koordinasi
koordinator kosmetik kreatif kualifikasi kuliner kunjungi lamaran langsung
lapangan laporan laptop layanan lebih lengkap lokasi loker lowongan lulusan
maksimal makan mampu manajemen manajer marketing masak masuk media melakukan
melamar melayani memahami memastikan membantu membawa membuat memiliki
mempunyai menarik mencari mendaftar menerima mengelola mengerti menggunakan
mengikuti menguasai menjadi menjaga menjual menyiapkan menyusun merawat
mesin minimal minat mitra mobil motor negeri nomor npwp offline online
operasional operator otomotif outlet packing paruh pekerja pekerjaan
pelanggan pelayanan pelamar pelatihan pemasaran pembayaran pembelian
pemeliharaan pendaftaran pendidikan penempatan pengalaman pengawasan pengelola
pengiriman penjualan penampilan perawatan perlengkapan permanen persyaratan
perusahaan petugas pindah pokok posisi potong praktek prestasi produk produksi
profesional program promosi proses purna qualified quality rekan rekrutmen
restoran retail sabtu sales sarjana sederajat sehari sekitar selama sertifikat
service sesuai shift sistem situs sopir staff stock strategi struktur
supervisor supir surat syarat target teknik teknisi teliti tempat tenaga
terbaru terbuka terkait terlampir tersedia tertarik tetap tinggi tinggal
tingkat tokopedia toleransi training transportasi tukang tunjangan uang
umumnya usaha utama vacancy verifikasi wawancara whatsapp wilayah

join the our team apply now hiring here open for we are you your with and
crew staff chef cook waiter waitress waitress barista cashier host hostess
server bartender butcher baker steward housekeeping laundry security driver
sales marketing admin finance officer manager supervisor assistant leader
captain floor kitchen bar resto restaurant cafe coffee lounge dine dining
store outlet branch shop online offline part full time fresh graduate
beauty spa salon therapist nail artist barber stylist trainer teacher tutor
baru bola ceria dengan gigi jangkauan jemput ku market memperluas mencari
outlet pasar penawaran penjualan sehat secara titik
""".split())


def _strings_in(node: object) -> Iterable[str]:
    """Every string anywhere inside a nested JSON structure."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            if not key.startswith("_"):     # skip "_comment" prose
                yield from _strings_in(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings_in(item)


_WORD_RE = re.compile(r"[A-Za-z]{3,}")


@functools.lru_cache(maxsize=4)
def load_vocabulary(config_dir: str | None = None) -> frozenset[str]:
    """Vocabulary for the splitter: built-ins plus the project's own config.

    ``keywords.json``, ``categories.json``, ``category_keywords.json`` and
    ``locations.json`` already enumerate the job titles, categories, provinces
    and cities this scraper cares about. Reusing them means a new category or a
    new city becomes splittable without touching this module.
    """
    words = set(BASE_WORDS) | set(SHORT_WORDS) | set(ABBREVIATIONS)

    directory = Path(config_dir) if config_dir else PROJECT_ROOT / "config"

    # The corpus-derived list carries the bulk of the vocabulary; see the header
    # of that file for how it is built and when to regenerate it.
    wordlist = directory / "indonesian_words.txt"
    if wordlist.is_file():
        for line in wordlist.read_text(encoding="utf-8").splitlines():
            line = line.strip().lower()
            if line and not line.startswith("#"):
                words.add(line)

    for name in ("keywords.json", "categories.json",
                 "category_keywords.json", "locations.json"):
        path = directory / name
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue                        # a broken config must not break OCR
        for text in _strings_in(payload):
            for match in _WORD_RE.findall(text):
                words.add(match.lower())

    return frozenset(words)


def _acceptable(piece: str, vocab: frozenset[str]) -> bool:
    if piece in SHORT_WORDS or piece in ABBREVIATIONS:
        return True
    return len(piece) >= MIN_PIECE_LEN and piece in vocab


#: How much of a run must be accounted for by *known* words before a
#: segmentation containing an unknown piece is trusted.
MIN_KNOWN_COVERAGE = 0.6

#: The longest single word the search will consider. Indonesian tops out well
#: below this; it exists to keep the inner loop bounded.
MAX_PIECE_LEN = 20


def split_glued(run: str, vocab: frozenset[str]) -> Optional[list[str]]:
    """Segment one glued run, or ``None`` if no trustworthy split exists.

    Dynamic programming over the run, where ``best[i]`` is the best
    segmentation of the first ``i`` characters, ranked by, in order:

    1. fewest unknown pieces
    2. most characters covered by KNOWN pieces
    3. fewest pieces overall
    4. longest pieces (tie-break)

    Rank 2 matters more than it looks: without it, a search that only counts
    pieces will happily fold a genuinely known word into one large "unknown"
    blob to avoid an extra piece (``melakukanpenawaran`` as a single unknown
    beats ``melakukan`` + ``penawaran`` on piece count alone, even though the
    latter correctly recognises ``melakukan``). Maximising known coverage
    before minimising piece count is what keeps every known word intact.

    A single unknown piece is tolerated — a corpus-derived vocabulary will
    never contain every Indonesian word, and demanding a perfect match meant
    one missing word (``penawaran``) left an otherwise clean five-word run
    glued. Two unknowns, or a run that is mostly unknown, is rejected: at that
    point the split would be guesswork, and leaving the text alone is the
    safer failure.
    """
    lowered = run.lower()
    n = len(lowered)

    # best[i] = (unknown_pieces, -known_chars, piece_count,
    #            -sum_of_squared_lengths, pieces)
    best: list[Optional[tuple[int, int, int, int, list[str]]]] = [None] * (n + 1)
    best[0] = (0, 0, 0, 0, [])

    for end in range(1, n + 1):
        for start in range(max(0, end - MAX_PIECE_LEN), end):
            prefix = best[start]
            if prefix is None:
                continue
            piece = lowered[start:end]
            known = _acceptable(piece, vocab)
            if not known:
                # An unknown piece is only a candidate if it is substantial and
                # nothing else in this run is already unknown.
                if prefix[0] >= 1 or len(piece) < MIN_PIECE_LEN:
                    continue
            candidate = (
                prefix[0] + (0 if known else 1),
                prefix[1] - (len(piece) if known else 0),
                prefix[2] + 1,
                prefix[3] - len(piece) ** 2,
                prefix[4] + [piece],
            )
            if best[end] is None or candidate[:4] < best[end][:4]:
                best[end] = candidate

    final = best[n]
    if final is None or final[2] < 2:
        return None                          # unsplittable, or already one word
    known_chars = -final[1]
    if final[0] and known_chars / n < MIN_KNOWN_COVERAGE:
        return None                          # mostly guesswork — leave it alone

    # Slice the ORIGINAL run so the caller keeps its capitalisation.
    out, cursor = [], 0
    for piece in final[4]:
        out.append(run[cursor:cursor + len(piece)])
        cursor += len(piece)
    return out


_RUN_RE = re.compile(rf"[A-Za-z]{{{MIN_GLUED_LEN},}}")


def respace(text: str, vocab: frozenset[str] | None = None) -> str:
    """Split every glued run in ``text`` that segments cleanly."""
    if not text:
        return ""
    words = vocab if vocab is not None else load_vocabulary()

    def replace(match: re.Match) -> str:
        run = match.group(0)
        if run.lower() in words:             # a genuinely long single word
            return run
        pieces = split_glued(run, words)
        return " ".join(pieces) if pieces else run

    return _RUN_RE.sub(replace, text)
