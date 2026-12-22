# chronoatlas-uploader

Automated Python + GitHub Actions bridge that pulls finished **CHRONOATLAS** 16:9 documentaries and thumbnails from a shared Google Drive queue (**Account A**), uploads them privately to the **CHRONOATLAS** YouTube Brand Account (**Account B**) at **10:30 PM PKT** daily, moves processed assets to an archive Drive folder, and records the YouTube URL in Google Sheets.

---

## Setup Checklist

### 1. Share Drive Folders & Tracker Sheet (Account A → Account B)
- [ ] On **Account A** (Google Drive), create (or locate) two folders—ideally inside one shared parent folder owned by Account A:
  - **Queue Folder** (`QUEUE_FOLDER_ID`): holds rendered `.mp4` videos and matching `.png`/`.jpg` thumbnails (e.g., `ep01.mp4`, `ep01_thumb1.png`, `ep01_thumb2.png`).
  - **Uploaded Folder** (`UPLOADED_FOLDER_ID`): archive destination for uploaded `.mp4` files and all matching thumbnails.
- [ ] Share **both Drive folders** with **Account B's Google email** as **Editor** (required so Account B can move files from Queue to Uploaded).
- [ ] Create/open your Google Sheet with a tab named **`Tracker`** and row 1 headers `A1:H1`:
  `Date | Filename | Topic | Chosen_Length | Title | Description | Tags | Status`
- [ ] Share the **`Tracker` Google Sheet** (`TRACKER_SHEET_ID`) with **Account B's Google email** as **Editor**.
- [ ] Copy the IDs from each URL:
  - Sheet URL: `https://docs.google.com/spreadsheets/d/<TRACKER_SHEET_ID>/edit`
  - Queue Folder URL: `https://drive.google.com/drive/folders/<QUEUE_FOLDER_ID>`
  - Uploaded Folder URL: `https://drive.google.com/drive/folders/<UPLOADED_FOLDER_ID>`

### 2. Enable Google APIs & Create OAuth Client (Account B)
- [ ] Sign in to [Google Cloud Console](https://console.cloud.google.com/) using **Account B** (owner/manager of the **CHRONOATLAS** YouTube channel) and create a project.
- [ ] Enable all **3 APIs** under **APIs & Services → Library**:
  1. **YouTube Data API v3**
  2. **Google Drive API**
  3. **Google Sheets API**
- [ ] Configure **APIs & Services → OAuth consent screen**:
  - Choose **External**, fill required app details, and set Publishing Status to **In production** *(prevents 7-day "Testing" refresh-token expiry)*.
  - Ensure your **CHRONOATLAS** channel is phone-verified in YouTube Studio *(required by YouTube for custom thumbnails via API)*.
- [ ] Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
  - Application type: **Desktop app**
  - Download the JSON file and save it in the project root as **`client_secrets.json`** *(gitignored)*.

### 3. Run `auth_once.py` Locally & Select `CHRONOATLAS`
- [ ] Install dependencies locally:
  ```bash
  pip install -r requirements.txt
  ```
- [ ] Run the one-time OAuth setup script:
  ```bash
  python auth_once.py
  ```
- [ ] In the browser window:
  1. Sign in with **Account B**.
  2. On the **"Choose an account / channel"** prompt, explicitly select the **`CHRONOATLAS` Brand Account** *(do not pick your personal profile)*.
  3. Click **Continue / Allow** for all requested permissions.
- [ ] Confirm the terminal prints:
  - `Channel Name : CHRONOATLAS`
  - `Channel ID   : UC...`
  - `Saved credentials to: .../token.json`

### 4. Add the 4 GitHub Secrets
- [ ] Push this repository (preferably **Private**) to GitHub.
- [ ] Open **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret Name | Value |
| :--- | :--- |
| `TOKEN_JSON` | Entire raw JSON contents of `token.json` |
| `TRACKER_SHEET_ID` | Google Sheet ID containing the `Tracker` tab |
| `QUEUE_FOLDER_ID` | Shared Google Drive folder ID for queued videos & thumbnails |
| `UPLOADED_FOLDER_ID` | Shared Google Drive folder ID for completed uploads |

### 5. Run the First Manual Test
- [ ] Place a test video (e.g., `test_ep01.mp4`) and thumbnail (`test_ep01.png` or `test_ep01_thumb1.png`) in the **Queue** Drive folder.
- [ ] Add a row in `Tracker!A2:H` with `Filename` = `test_ep01.mp4` and `Status` (column `H`) = `Ready`.
- [ ] In GitHub, open **Actions → Daily CHRONOATLAS Upload → Run workflow → Run workflow**.
- [ ] Verify all 4 outcomes:
  1. Video appears in **CHRONOATLAS YouTube Studio** as **Private** (Category: Education, Not Made for Kids) with clean title, description, and tags.
  2. Custom thumbnail is applied.
  3. `.mp4` and all matching thumbnails moved from **Queue** to **Uploaded** in Google Drive.
  4. `Tracker!H{row}` updated to `Uploaded (https://youtu.be/<VIDEO_ID>)`.
