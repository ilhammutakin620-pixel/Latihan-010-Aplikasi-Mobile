# Notification API — REST API Backend (Flask + MySQL + FCM)

> **Tugas Praktikum Pertemuan 10 — Pemrograman Mobile Lanjutan (KB1185)**  
> **Dosen Pengampu:** IKetut Gunawan, S.Kom., M.T.I.  
> **Program Studi:** Teknik Informatika (`TI 24 P SE 1`) — ITB Bina Sarana Global

---

## Identitas Mahasiswa

| Keterangan | Detail |
| :--- | :--- |
| **Nama** | Muhammad Ilham Muttaqim |
| **NIM** | `1124160073` |
| **Kelas** | `TI 24 P SE 1` |
| **Email Kampus** | `1124160073@global.ac.id` |
| **Firebase Project ID** | `flutter-projectse1-87fc2` |

---

## Arsitektur Sistem

Backend ini dibangun menggunakan **Python Flask** dan **MySQL (`kampus_notif`)** sebagai jembatan antara **Web Admin** dan **Aplikasi Mobile Flutter (`login_firebase`)**, serta terintegrasi langsung dengan **Firebase Cloud Messaging (HTTP v1 API)** menggunakan `service-account.json`.

```mermaid
flowchart LR
    Web["Web Admin / Postman\n(Header: X-API-Key)"] --> API["Flask REST API\n(localhost:5000)"]
    Flutter["Aplikasi Flutter (Android)\n(Bearer Firebase ID Token)"] --> API
    API <--> DB[("MySQL\nkampus_notif")]
    API --> FCM["Firebase Cloud Messaging\n(HTTP v1 API)"]
    FCM --> Flutter
```

---

## Fitur Utama

1. **Manajemen Data User (`users`)**: pencarian, filter Prodi & Role, penambahan user baru (`POST /api/users`) lengkap dengan kolom `alamat`, validasi input (`422`), dan pencegahan duplikasi NIM (`409`).
2. **Manajemen Perangkat (`devices`)**: menyimpan FCM token HP mahasiswa dan menghapus otomatis token yang tidak aktif.
3. **Pengiriman & Riwayat Notifikasi (`notifications` & `notification_recipients`)**: mendukung target `user`, `all`, dan `topic`, lampiran gambar (`image_url`), serta pencatatan status kirim FCM dan status baca.

---

## Daftar Endpoint Admin API

Semua endpoint di bawah prefix `/api` dilindungi oleh header `X-API-Key` (kecuali `/api/health`).

| Method | Endpoint | Keterangan |
| :---: | :--- | :--- |
| `GET` | `/api/health` | Cek status server aktif (tanpa autentikasi) |
| `GET` | `/api/stats` | Ringkasan jumlah user, device, notifikasi, dan unread |
| `GET` | `/api/users` | Daftar user (`?search=&prodi=&role=&angkatan=`) |
| `POST` | `/api/users` | Tambah user baru (nama, email, NIM, alamat, prodi, angkatan, no. HP) |
| `GET` | `/api/users/<id>` | Detail user beserta device & statistik notifikasi |
| `PUT` | `/api/users/<id>` | Perbarui profil user (partial update + validasi) |
| `DELETE` | `/api/users/<id>` | Hapus user beserta device & kotak masuknya (`CASCADE`) |
| `GET` | `/api/prodi` | Daftar prodi unik untuk dropdown filter |
| `GET` | `/api/devices` | Daftar perangkat Android terdaftar beserta pemiliknya |
| `DELETE` | `/api/devices/<id>` | Hapus perangkat terdaftar |
| `GET` | `/api/notifications` | Daftar riwayat notifikasi terkirim |
| `GET` | `/api/notifications/<id>` | Detail notifikasi, daftar penerima, dan respons FCM |
| `POST` | `/api/notifications` | Kirim push notification via FCM & simpan ke MySQL |

---

## Cara Menjalankan Proyek (Lokal)

1. Nyalakan **Laragon** (`Start All`, MySQL port `3306`), lalu import `schema.sql` dan `seed.sql` ke MySQL.
2. Salin `.env.example` menjadi `.env`, isi `ADMIN_API_KEY`, dan letakkan `service-account.json` di folder root proyek *(keduanya diabaikan `.gitignore`)*.
3. Jalankan server Flask:
```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```
Server berjalan di `http://localhost:5000` (Web Admin) dan `http://localhost:5000/api/health`.

---

## Dokumentasi Hasil Pengujian

### 1. Halaman Kirim Notifikasi (Web Admin)
- **URL:** `http://localhost:5000/`
- **Deskripsi:** Pengisian form kirim notifikasi dengan target **Satu user** (`Muhammad Ilham Muttaqim — 1124160073@global.ac.id · 1 device`), judul, isi pesan, URL gambar, dan data tambahan `kategori=pengumuman`.

![Form Kirim Notifikasi Web Admin](docs/screenshots/01-web-admin-send.jpg)

### 2. Bukti Request & Response (`POST /api/notifications`)
- **Endpoint:** `POST /api/notifications`
- **Deskripsi:** Respons API mengembalikan `"success": true`, `"status": 200` dari FCM untuk `1124160073@global.ac.id`, `"sent_count": 1`, dan `"failed_count": 0`.

![Bukti Request & Response Web Admin](docs/screenshots/02-web-admin-response.jpg)

### 3. Halaman Daftar Perangkat (`Device`)
- **URL:** `http://localhost:5000/devices`
- **Deskripsi:** Menampilkan perangkat Android terdaftar (`Xiaomi Redmi`) milik `Muhammad Ilham Muttaqim (1124160073@global.ac.id)` beserta potongan FCM token dan waktu aktif terakhir.

![Daftar Device Terdaftar](docs/screenshots/03-web-admin-devices.jpg)

### 4. Halaman Riwayat Notifikasi (`Riwayat`)
- **URL:** `http://localhost:5000/history`
- **Deskripsi:** Menampilkan log seluruh notifikasi yang telah dikirim beserta tujuan, status `Push FCM (1 ok)`, dan rasio status baca.

![Riwayat Notifikasi Web Admin](docs/screenshots/04-web-admin-history.jpg)

### 5. Tampilan Notifikasi Masuk di Aplikasi Flutter (HP Android)
- **Deskripsi:** Notifikasi push dari Web Admin diterima langsung di HP Android dan menampilkan halaman **Detail Notifikasi** bertema *Dark Mode* lengkap dengan gambar, badge `PENGUMUMAN`, serta payload `kategori` dan `notification_id`.

![Detail Notifikasi Flutter Android](docs/screenshots/05-flutter-notification-detail.jpg)
