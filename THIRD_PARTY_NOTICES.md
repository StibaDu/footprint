# Third-party notices

Footprint's own code is licensed under the MIT License (see `LICENSE`). The
following third-party works are included or required by this project and remain
under their own licenses.

## Tarnblau broker catalog

This project includes a copy of the data broker catalog from **Tarnblau**:

- Project: https://github.com/SomnaiseResearch/tarnblau
- Copyright: 2026 Tarnblau contributors, stewarded by Somnaise Research
- License: Apache License 2.0

The copied files live in `data/catalog/brokers/`. They are unmodified broker
records (JSON) compiled and verified by the Tarnblau project. The license text is
in `licenses/Tarnblau-LICENSE`, and Tarnblau's notice is in
`licenses/Tarnblau-NOTICE`.

Footprint is an independent local tool. It is not affiliated with, endorsed by,
or sponsored by Tarnblau or Somnaise Research. The Tarnblau name and marks are
not used as Footprint branding.

Broker contact details and legal information in the catalog are general
information, not legal advice. Always check a draft before sending it.

## Bundled fonts

The interface uses two fonts served locally from `app/static/fonts/`:

- **Host Grotesk** — Copyright 2023 The Host Grotesk Project Authors
  (https://github.com/Element-Type/HostGrotesk). Licensed under the SIL Open
  Font License, Version 1.1. License text: `licenses/HostGrotesk-OFL.txt`.
- **Atkinson Hyperlegible Mono** — Copyright 2020-2024 The Atkinson Hyperlegible
  Mono Project Authors
  (https://github.com/googlefonts/atkinson-hyperlegible-next-mono). Licensed
  under the SIL Open Font License, Version 1.1. License text:
  `licenses/AtkinsonHyperlegibleMono-OFL.txt`.

## Python packages

Runtime dependencies are listed in `pyproject.toml` and resolved in `uv.lock`.
They retain their own licenses (including FastAPI, Starlette, Jinja2, httpx,
BeautifulSoup4, cryptography, APScheduler, tldextract, Playwright, and Uvicorn).
