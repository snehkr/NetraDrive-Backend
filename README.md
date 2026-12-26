# 🚀 NetraDrive API

<div align="center">
<img src="https://ik.imagekit.io/snehkr/NetraDrive/ndrive.logo_IfnYbn-s90.jpeg" alt="NetraDrive Logo" width="200">
<h1>NetraDrive: Your Personal Cloud</br> Powered by Telegram</h1>

<p>
  <b>A powerful, secure, and feature-rich backend for a Google Drive-like service that ingeniously leverages Telegram's unlimited cloud storage.</b>
</p>

<img src="https://img.shields.io/badge/Python-3.12+-blue?style=for-the-badge&logo=python" alt="Python 3.12+">
<img src="https://img.shields.io/badge/FastAPI-0.100+-green?style=for-the-badge&logo=fastapi" alt="FastAPI">
<img src="https://img.shields.io/badge/MongoDB-5.0+-brightgreen?style=for-the-badge&logo=mongodb" alt="MongoDB">
<img src="https://img.shields.io/badge/License-MIT-blue.svg?style=for-the-badge" alt="License: MIT">

</div>

---

## 💡 Core Concept

NetraDrive is built on a simple yet powerful premise: why pay for cloud storage when Telegram offers a robust, fast, and unlimited personal cloud?

This backend API acts as the brain of the operation. It manages users, file and folder metadata, permissions, and the directory structure, while all the actual file data is securely stored in a private Telegram chat. This hybrid approach gives you a rich user experience with virtually limitless storage capacity.

## ✨ Key Features

<ul>
  <li>🗂️ <strong>Full File & Folder Management</strong>: Create, rename, move, and list files and folders with a hierarchical structure.</li>
  <li>📤 <strong>High-Performance Uploads</strong>: Upload files up to 1.5 GB, with SHA256 hashing to prevent content duplication.</li>
  <li>🔗 <strong>Asynchronous URL Uploads</strong>: Initiate downloads from a URL in the background. The API handles the download and upload to Telegram seamlessly.</li>
  <li>📊 <strong>Real-time Task Progress</strong>: Monitor active tasks (like URL uploads) in real-time using WebSockets.</li>
  <li>📥 <strong>Safe & Secure Downloads</strong>: Stream downloads in chunks, ensuring efficient memory usage.</li>
  <li>👁️ <strong>In-Browser File Previews</strong>: Generate previews for common file types that can be viewed directly in the browser.</li>
  <li>🔐 <strong>JWT-Based Authentication</strong>: Secure endpoints with access and refresh tokens for persistent login sessions.</li>
  <li>🗑️ <strong>Soft & Hard deletes</strong>: Move items to a bin (and restore them) or delete them permanently. Folder deletions are fully recursive.</li>
  <li>⭐ <strong>Starred Items</strong>: Mark important files and folders for quick access.</li>
  <li>🔎 <strong>Powerful Search</strong>: Quickly find any file or folder with case-insensitive search.</li>
  <li>🌳 <strong>Folder Tree & Breadcrumbs</strong>: Efficiently fetch the entire directory tree or the path to a specific folder.</li>
  <li>📈 <strong>Storage Usage Calculation</strong>: Instantly calculate the total storage space used by a user.</li>
</ul>

---

## 🛠️ Technology Stack

| Category              | Technology                                                   |
| :-------------------- | :----------------------------------------------------------- |
| **Backend Framework** | FastAPI                                                      |
| **Database**          | MongoDB with Motor (for asynchronous operations)             |
| **File Storage**      | Telegram API (via a service like Pyrogram)                   |
| **Authentication**    | JWT (JSON Web Tokens) with OAuth2PasswordRequestForm         |
| **Data Validation**   | Pydantic V2                                                  |
| **Real-time Comms**   | WebSockets                                                   |
| **Async HTTP Client** | `httpx` (for URL downloads), `aiofiles` (for async file I/O) |

---

## 🏗️ Project Architecture

The API is structured into logical, decoupled modules for maintainability and scalability.

```mermaid
graph TD
    subgraph Client
        A[Web / Mobile App]
    end

    subgraph NetraDrive API FastAPI
        direction LR
        R{Routers}
        S{Services}
        M{Models}
        R --> S
        S --> M
    end

    subgraph Data Layer
        direction TB
        DB[🗄️ MongoDB Metadata]
        TG[📄 Telegram File Storage]
    end

    A -- "REST API / WebSocket" --> R
    S -- "DB Operations" --> DB
    S -- "File I/O" --> TG
```

## ⚙️ Getting Started

Follow these steps to get the NetraDrive API server running on your local machine.

### Prerequisites

- Python 3.10+
- MongoDB Server
- A Telegram account with an API ID and hash from [my.telegram.org](https://my.telegram.org)
- `libmagic` (optional; improves file type detection for URL uploads)

### Setup

- Clone the repository:

  ```bash

  git clone https://github.com/snehkr/netradrive-backend.git

  cd netradrive-backend

  ```

- Create a virtual environment and install dependencies:

  ```bash

  python -m venv venv

  source venv/bin/activate # On Windows, use venv\Scripts\activate`

  pip install -r requirements.txt

  ```

- Set up Environment Variables:
  - Copy `example.env` to `.env` in the root directory and fill in the values. The optional settings are documented in the same file.

  - Create the Telegram session string with `python generate_session.py` and paste it into `TELEGRAM_SESSION_STRING`.

- Run the server:

  ```bash
  uvicorn main:app --reload
  ```

- Access the API Docs:
  - Navigate to `http://127.0.0.1:8000/docs` in your browser to see the interactive Swagger UI.

> **Run a single worker.** Transfer progress, cancellation and rate limits live in memory, so `--workers 2` or several instances would each see only part of them.

### Upgrading from 1.0

Version 1.0 skipped nested folders when binning or deleting, and left wrong folder sizes behind. After upgrading, check your data and repair it:

```bash
python -m scripts.repair_folders          # report only
python -m scripts.repair_folders --apply  # write the changes
```

Pending `size_dirty` folder size repairs also run automatically on startup.

Clients need these changes:

- `/tasks` endpoints now require a login and always act on the signed-in user.
- The WebSocket moved to `/api/v1/ws/tasks`. Send `{"token": "<access token>"}` as the first message.
- Name conflicts and duplicate uploads answer `409` instead of `400`; an unverified login answers `403` instead of `401`.
- Listing the bin returns only its top level. A binned folder's contents come and go with it.

## 📖 API Endpoint Documentation

Here is a summary of the available API endpoints. All endpoints are prefixed with /api/v1.

| Endpoint                                                 | Method   | Description                                                   |
| -------------------------------------------------------- | -------- | ------------------------------------------------------------- |
| **🔐 Authentication (`/api/v1/auth`)**                   |          |                                                               |
|                                                          |          |                                                               |
| `/signup`                                                | `POST`   | Register a new user.                                          |
| `/token`                                                 | `POST`   | Login to get access and refresh tokens.                       |
| `/refresh_token`                                         | `POST`   | Generate a new access token using a refresh token.            |
| `/verify-email`                                          | `GET`    | Verify a user email                                           |
| `/resend-verification`                                   | `POST`   | Send a new verification email.                                |
| `/forgot-password`                                       | `POST`   | Email a password reset link.                                  |
| `/reset-password`                                        | `POST`   | Set a new password with a reset token (works once).           |
| `/change-password`                                       | `POST`   | Change the password and sign out other sessions.              |
|                                                          |          |                                                               |
| **🗂️ Folders (`/api/v1/folders`)**                       |          |                                                               |
|                                                          |          |                                                               |
| `/`                                                      | `POST`   | Create a new folder.                                          |
| `/`                                                      | `GET`    | List folders in a given parent folder (or root).              |
| `/tree`                                                  | `GET`    | Get the entire nested folder tree structure.                  |
| `/{folder_id}/path`                                      | `GET`    | Get the breadcrumb path for a folder.                         |
| `/{folder_id}/bin`                                       | `PUT`    | Recursively move a folder and its contents to the bin.        |
| `/{folder_id}/restore`                                   | `PUT`    | Recursively restore a folder and its contents from the bin.   |
| `/{folder_id}`                                           | `DELETE` | Permanently and recursively delete a folder and its contents. |
|                                                          |          |                                                               |
| **📄 Files (`/api/v1/files`)**                           |          |                                                               |
|                                                          |          |                                                               |
| `/upload`                                                | `POST`   | Upload a file from your computer.                             |
| `/`                                                      | `GET`    | List files in a given folder (or root).                       |
| `/recent`                                                | `GET`    | List the most recently added files.                           |
| `/{file_id}/download`                                    | `GET`    | Download a file (supports ranges).                            |
| `/{file_id}/link`                                        | `POST`   | Create a private, short-lived URL for previews and downloads. |
| `/{file_id}/stream?token=`                               | `GET`    | Open such a URL. Needs no login.                              |
| `/{file_id}/thumbnail`                                   | `GET`    | Get a small WebP preview of an image.                         |
| `/{file_id}/bin`                                         | `PUT`    | Move a file to the bin.                                       |
| `/{file_id}/restore`                                     | `PUT`    | Restore a file from the bin.                                  |
| `/{file_id}`                                             | `DELETE` | Permanently delete a file.                                    |
|                                                          |          |                                                               |
| **⚙️ File/Folder Actions (`/api/v1/`)**                  |          |                                                               |
|                                                          |          |                                                               |
| `/files/search/?q={query}`                               | `GET`    | Search for files and folders.                                 |
| `/files/{file_id}/preview`                               | `GET`    | Preview a file in the browser.                                |
| `/{item_type}/{item_id}/rename`                          | `PUT`    | Rename a file or folder (`file`/`files`, `folder`/`folders`). |
| `/{item_type}/{item_id}/move`                            | `PUT`    | Move a file or folder (`file`/`files`, `folder`/`folders`).   |
| `/{item_type}/{item_id}/star`                            | `PUT`    | Star a file or folder (`file`/`files`, `folder`/`folders`).   |
| `/{item_type}/{item_id}/unstar`                          | `PUT`    | Unstar a file or folder (`file`/`files`, `folder`/`folders`). |
|                                                          |          |                                                               |
| **📥 URL Downloads (`/api/v1/`)**                        |          |                                                               |
|                                                          |          |                                                               |
| `/upload/from-url`                                       | `POST`   | Submit a URL to be downloaded in the background.              |
| `/upload/status/{job_id}`                                | `GET`    | Get the status and progress of a URL download job.            |
|                                                          |          |                                                               |
| **🗑️ Bin (`/api/v1/bin`)**                               |          |                                                               |
|                                                          |          |                                                               |
| `/`                                                      | `DELETE` | Permanently delete everything in the bin.                     |
|                                                          |          |                                                               |
| **🔗 Sharing (`/api/v1/share`)**                         |          |                                                               |
|                                                          |          |                                                               |
| `/generate/{file_id}`                                    | `POST`   | Create a public link, optionally with an expiry.              |
| `/`                                                      | `GET`    | List your public links.                                       |
| `/{link_id}`                                             | `DELETE` | Stop sharing.                                                 |
| `/s/{link_id}` (no prefix)                               | `GET`    | Open a shared file. Add `?download=true` to save it.          |
|                                                          |          |                                                               |
| **👤 Users (`/api/v1/users`)**                           |          |                                                               |
|                                                          |          |                                                               |
| `/me`                                                    | `GET`    | Get the current user's profile.                               |
| `/me/storage`                                            | `GET`    | Get storage usage, split by type, and the upload limits.      |
|                                                          |          |                                                               |
| **📢 Tasks & WebSockets (`/api/v1/tasks & /api/v1/ws`)** |          |                                                               |
|                                                          |          |                                                               |
| `/tasks/`                                                | `GET`    | Get your running and recently finished transfers.             |
| `/tasks/cancel/{task_id}`                                | `POST`   | Cancel an active transfer task.                               |
| `/tasks/history`                                         | `GET`    | Get your past transfers from the database.                    |
| `/ws/tasks`                                              | `WS`     | WebSocket endpoint for real-time task updates.                |

---

## 🤝 Contributing

Contributions are welcome! Please fork the repo and submit a pull request with your changes.

---

## 📜 License

MIT License © 2025-26 Sneh Kr.
