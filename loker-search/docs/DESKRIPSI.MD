How the **Deskripsi** (description) block of a vacancy gets filled in `data/clean/*.txt`.

The output stays in Indonesian because that's what job seekers read, so the headings and examples here are kept as they appear.

## Headings that count as "Deskripsi"

On a flyer or in a caption, this part usually sits under one of these:

- Deskripsi Pekerjaan
- Job Desc
- Tugas Utama
- Benefit
- Fasilitas

All of them land in the **Deskripsi** field: pay, perks, hours, duties. Basically anything about the job, not about the applicant.

## Empty template

```
WE ARE HIRING!
(Position)

Benefit
(Perks, pay and so on)

Deskripsi Pekerjaan / Tugas Utama
(Optional. Nothing there? Just write "-")

Berkas
(Documents to bring or send. LEFT OUT if the flyer doesn't mention any,
no "-" here)

Lokasi / Penempatan

Informasi Tambahan
(Clearly important text that fits nowhere else, like the subject line for
the application email. LEFT OUT when empty, no "-" here)

Contact Person
(Usually the email for CVs and a WhatsApp number. Two WhatsApp numbers on
the flyer? Write both, not just one)
```

**Contact Person always goes last.** Any section added later slots in above it, never below.

`Berkas` and `Informasi Tambahan` disappear when empty; every other section is always there, with "-" when there's nothing to say. Most flyers don't mention documents or leave stray text, so writing "-" in both would add two empty headings to nearly every vacancy.

## Filled-in example (final format, plain text, no "-")

```
WE ARE HIRING!
ACCOUNT OFFICER

Benefit
Gaji Sesuai UMR
Tunjangan Hari Raya (THR)
Insentif / Bonus
BPJS Kesehatan & Ketenagakerjaan
Sepeda Motor dan BBM
Mess (Khusus Perempuan)
Beasiswa Kuliah
Jenjang Karir BUMN dan Pelatihan Karyawan
Kendaraan operasional

Deskripsi Pekerjaan
Mensosialisasikan Produk PNM Mekaar Kepada Calon Nasabah
Melakukan Uji Kelayakan Pada Calon Nasabah
Melakukan Pertemuan Kelompok Mingguan Dengan Para Nasabah
Mendampingi Nasabah Dalam Proses Pembiayaan PNM Mekaar
Mengumpulkan Angsuran Nasabah

Berkas
Lamaran & CV
KTP
Kartu Keluarga
Ijazah Pendidikan Terakhir
dan Dokumen Pendukung Lainnya

Lokasi
Kota Medan - Deli Serdang

Contact Person
082316413372 Nama Kontak Satu (Support Rekruitment)
085722981391 Nama Kontak Dua (Support Rekruitment)
```

One line, one point, no dash in front. This plain text goes into `data/clean/*.txt` as is, ready to paste into the form.

## One post, several positions

Sometimes one post opens several positions: one image lists a few roles ("Posisi: Kasir, Pramuniaga, OB"), or it's a carousel and another slide turns out to be another role. Each position is then its own vacancy, with its own title, description, requirements and category. No merging.

- Roles listed on **one image** with one shared Kualifikasi/Benefit block all get the same description and requirements, since the source only has that one block. Only the title and category differ.
- A role that shows up on a **later slide** takes its description and requirements from that slide only.
- If the extra slide isn't a new role (a photo of the workplace, a QR code, the same flyer again), skip it. No empty entries.

See `docs/PERSYARATAN.MD` for the headings that count as requirements.
