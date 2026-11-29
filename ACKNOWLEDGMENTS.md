# Acknowledgments

## Upstream project

This repository builds on **STRATA**, created and shared by **Niko1221** and the Strata contributors.

* Upstream project: <https://github.com/niko1221/strata>
* Upstream licence: MIT, "Copyright (c) 2026 Niko1221 and the Strata contributors"

Thank you, Niko1221, for creating STRATA and sharing it openly. The STRATA inference server, its web UI and its OpenAI-compatible API are the foundation this project depends on. STRATA is the upstream project; this repository is not a replacement for it and does not redistribute its inference engine.

## What this repository adds

This is an independent integration built around STRATA 0.1.69. It adds:

* serving the STRATA web UI from Windows at `http://127.0.0.1:18100/strata/`
* conversation storage in a local Windows SQLite database (the single source of truth) through a replacement `chatstore.js` adapter
* password authentication with sessions and CSRF protection
* a streaming (SSE) proxy that keeps the UI's reasoning and tool-call display working
* a read-only Kaggle compatibility check and notes for the Kaggle workflow
* tests, install, backup and restore documentation

## What comes from STRATA

The folder `chat_manager/strata_ui/web/` (and the identical original copy under `chat_manager/_backups/strata_ui_0.1.69_20261129/web/`) is the STRATA 0.1.69 web UI. It is unmodified except for one file, `chatstore.js`, which was replaced by our SQLite adapter (`chat_manager/strata_ui_shim/chatstore.js`). Every other file is byte-identical to the upstream copy; `MANIFEST.sha256` lists the hashes. Third-party components inside it (for example KaTeX) keep their own licences, which ship in the same folders.

## Licensing

STRATA is released under the MIT License. The upstream licence text is kept unchanged in [docs/STRATA_LICENSE_MIT.txt](docs/STRATA_LICENSE_MIT.txt) (it is identical to the `LICENSE` file in the upstream repository, checked when this file was written). The MIT licence requires that its copyright notice and permission notice stay with copies or substantial portions of the software, so that file must stay with the STRATA UI files in this repository and in any copy of them.

This acknowledgment does not change or replace any upstream licence. The files we wrote ourselves, which are everything outside the STRATA UI copy, do not have a licence file yet. Until the repository owner adds one, no licence is granted for them beyond what applicable law and GitHub's terms allow.

## No endorsement

This is an unofficial, independent project. It is not affiliated with, endorsed by, or supported by Niko1221 or the Strata contributors. Questions and problems with this integration belong in this repository's issues, not in the upstream project's. Problems with STRATA itself belong upstream.
