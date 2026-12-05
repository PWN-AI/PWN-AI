# PWN-AI API

The Express/TypeScript API launches the Python runner for autonomous sessions
and uses the same configured OpenAI-compatible chat provider for chat requests.
The runner reads tool documentation, NVD/CWE knowledge, prior scans and evidence
from PostgreSQL. It rebuilds FAISS in memory from pgvector rows.

## Requirements

- Node.js 18+ and Python with the repository's `requirements.txt` installed.
- The PostgreSQL knowledgebase set up as described in
  [`ai/knowledgebase/README.md`](../ai/knowledgebase/README.md).
- A repo-root ignored `.env` containing `PWN_AI_KB_DSN` and the API key for the
  provider selected in [`ai/config/models.yaml`](../ai/config/models.yaml).
  The checked-in roles use `COHERE_API_KEY`; `Z_AI_API_KEY` is available for
  chat roles when that account has an active balance.
- API settings from [`.env.example`](.env.example), especially `JWT_SECRET`.

```bash
cd api
npm ci
npm run build
npm start
```

For development, run `npm run dev` instead of the last two commands. The API
loads the Python interpreter from `PYTHON_PATH` or the repository's `.venv`.

## Routes

| Route | Purpose |
| --- | --- |
| `GET /api/health` | Express process health; no authentication. |
| `POST /api/auth/register` | Register a user. |
| `POST /api/auth/login` | Obtain a bearer token. |
| `POST /api/chat/completions` | Chat using the configured head model. |
| `POST /api/chat/session` | Start an autonomous Python session. |
| `GET /api/chat/models` | List models and providers selected by role. |
| `GET /api/chat/health` | Make a small live request to the configured chat API. |

Chat routes require `Authorization: Bearer <token>`. A completion request has
`messages: [{"role":"user","content":"Hello"}]` and may set `stream: true`.
The optional `model` must match the configured head model. A session request
requires `goal` and exactly one of `targetUrl` or `targetRequestFile`; runtime
limits, output path, authentication fields and `stream` may also be supplied.
See [`src/controllers/chat.controller.ts`](src/controllers/chat.controller.ts)
for the accepted session fields.

The API spawns the Python code with the same model configuration as `main.py`.
There is no separate provider switching endpoint. To change a role's model,
edit `ai/config/models.yaml` and restart the API.
