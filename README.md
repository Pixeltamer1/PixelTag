# PixelTag

**Lossless image metadata protection, anti-AI opt-out signals, and Ed25519 cryptographic provenance signing — without modifying a single pixel.**

Built for digital artists, 3D renders, textures, and design assets by **Pixel Tamer**.

---

## Features

- **100% Lossless Pixel Integrity:** Never re-encodes or degrades your image pixels.
- **Anti-AI Opt-Out Signals:** Embeds `noai`, `noimageai`, `plus:DataMining` (`DMI-PROHIBITED-GENAIMLTRAINING`), and `AI-Training: Prohibited` across XMP, EXIF, and PNG text chunks.
- **Cryptographic Provenance (Ed25519 + SHA-256):** Signs your image data locally using an asymmetric Ed25519 keypair to prove authorship and detect later edits (`SIGNED & INTACT` vs. `TAMPERED`).
- **Privacy First (Local & Offline):** Everything runs locally on your CPU. No cloud uploads, no tracking.
- **GPS / Camera EXIF Stripping:** Removes location, camera, and lens metadata before sharing.
- **Metadata & Integrity Inspector:** Inspect embedded headers, raw metadata, signing timestamp, key fingerprint, and copy full verification reports.
- **Batch Processing & Drag-and-Drop:** Supports `PNG`, `JPG`, `JPEG`, and `WEBP`.

---

## Download (Windows)

1. Go to the **[Releases](https://github.com/Pixeltamer1/PixelTag/releases)** page.
2. Download **`PixelTag.exe`** from the latest release (`v1.0.0`).
3. Double-click to run — **no Python installation required**.

> **Note:** Windows SmartScreen may show a warning because the `.exe` is not code-signed. Click **More info → Run anyway** to launch.

---

## How to Use

1. **Tag Images:** Drag and drop images or a folder into the queue, enter your Creator name, Copyright notice, and optional Website/handle, then click **Protect & Save**.
2. **Inspect Metadata:** Switch to the **Inspect Metadata** tab to verify embedded AI opt-out headers, GPS removal, cryptographic signature status (`SIGNED & INTACT` / `TAMPERED` / `UNSIGNED`), and copy a full report.
3. **Export Public Key:** Click **Export Public Key** inside the *Protection Rules* card to share your `.pem` public key with clients or platforms so they can verify your authorship.

---

## Key & Settings Storage

PixelTag stores your persistent signing keys and preferences in:

```text
%APPDATA%\PixelTag
```

- **Important:** Back up `pixeltag_private.pem` somewhere safe. If you lose it, you cannot sign future images with the same identity. **Never share it or commit it to Git.**
- Your public key fingerprint is safe to publish on your portfolio, store, or profile.

---

## Run from Source

```powershell
git clone https://github.com/Pixeltamer1/PixelTag.git
cd PixelTag
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\pythonw main.py
```

### Build the `.exe`

```powershell
.\build_exe.bat
```

The standalone executable will be output to `dist\PixelTag.exe`.

---

## Official Creator Verification

- **Creator:** Pixel Tamer
- **Official Public Key Fingerprint:** `D030-D747-CB04-541B`

---

## Important Note on AI Protection

Metadata signals and cryptographic signatures prove ownership and declare AI opt-out preferences for compliant systems, without altering your artwork. They **do not** technically prevent non-compliant AI models from reading visible pixels.

---

## License

MIT License © 2026 Pixel Tamer
