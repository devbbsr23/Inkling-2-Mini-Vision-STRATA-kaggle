# OpenAI-compatible endpoint

| Where | Address | Owner |
|---|---|---|
| Inside Kaggle | `127.0.0.1:8080` | the STRATA server (`strata.py serve`, OpenAI-style `/v1/*`, API key required) |
| Inside Kaggle | `127.0.0.1:8090` | the web-tool gateway (`web_tool/gateway/server.py`); adds tools, proxies the rest to 8080 |
| **On the PC** | **`http://127.0.0.1:18080/v1`** | SSH forward of Kaggle 8080 (opened by `link_with_pc.py`) |
| On the PC | `http://127.0.0.1:18090/v1` | SSH forward of Kaggle 8090 (with web tools; `choices` plus a `gateway` trace field) |
| On the PC | `http://127.0.0.1:18100/strata/` | the Chat Manager (UI, login required); its `/strata/v1/chat/completions` relay adds the server-side key |

`http://127.0.0.1:8080/v1` does **not** exist on the PC (nothing listens there) unless you add an SSH forward yourself; that is outside this repo.

Use it from any OpenAI client: base URL `http://127.0.0.1:18080/v1`, API key = the Kaggle STRATA key (fresh each Kaggle session), model `inkling-2-mini-sq-20`.
Keep the key in the client's local settings or in the `OPENAI_API_KEY` environment variable, never in a file in this repo.

Check it: `python tools/check_openai_endpoint.py [--base-url http://127.0.0.1:18080/v1]` (loopback only; the key is never printed).
The Chat Manager's upstream gateway is configurable with `app.py serve --upstream http://127.0.0.1:18090`.
