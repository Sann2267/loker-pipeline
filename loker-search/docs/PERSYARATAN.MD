How the **Persyaratan** (requirements) block of a vacancy gets filled in `data/clean/*.txt`.

The output stays in Indonesian because that's what job seekers read, so the headings and examples here are kept as they appear.

## Headings that count as "Persyaratan"

On a flyer or in a caption, this part usually sits under one of these:

- Persyaratan
- Kualifikasi
- Persyaratan Umum
- Persyaratan Khusus
- Syarat

All of them land in the **Persyaratan** field: things about the applicant, like age, education or experience. What the job involves goes to Deskripsi instead, see `docs/DESKRIPSI.MD`.

## Filled-in example (final format, plain text, no "-")

```
PERSYARATAN
Perempuan
Usia 18-30 Tahun
Pendidikan SMA Sederajat - S1
Sehat Jasmani & Rohani
Mampu Mengendarai Sepeda Motor
Tidak Sedang Kuliah
Terbiasa dengan Pekerjaan Lapangan
```

One line, one point, no dash in front. This plain text goes into `data/clean/*.txt` as is.

## Documents are NOT requirements

Anything the applicant has to attach gets its own `Berkas` heading in **Deskripsi** (see `docs/DESKRIPSI.MD`). Don't put these under Persyaratan:

```
Lamaran & CV
KTP
Kartu Keluarga
Ijazah Pendidikan Terakhir
dan Dokumen Pendukung Lainnya
```

What splits them is what the line actually says. "Ijazah terakhir" is a document. "Pendidikan minimal SMA/SMK" and "Memiliki SIM C" are about the applicant and just happen to mention a document, so they stay here.

## One post, several positions

Same deal as Deskripsi: if a post opens several positions, whether listed on one image or spread over carousel slides, each one gets its own Persyaratan instead of one giant list. Full rules are in `docs/DESKRIPSI.MD` under "One post, several positions".
