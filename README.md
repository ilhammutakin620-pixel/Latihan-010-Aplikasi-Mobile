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
