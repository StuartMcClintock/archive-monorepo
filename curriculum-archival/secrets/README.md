# Credentials

Git ignores everything in this folder except this file. Create three files here, each holding one key and nothing else:

| File | Needed when |
|---|---|
| `anthropic_api_key` | the model provider is `anthropic` and the backend is `api` |
| `openai_api_key` | the model provider is `openai` and the backend is `api` |
| `brave_api_key` | `search.provider` is `"brave"` |

Docker Compose needs all three files to exist, so leave the ones you do not use empty:

```
touch secrets/anthropic_api_key secrets/openai_api_key secrets/brave_api_key
chmod 600 secrets/*_api_key
```

Then paste each key with an editor. Do not use `echo`, which would leave the key in your shell history.

The `cli` backend uses no key from here. Its sign-in is kept in a Docker volume (`docs/llm-backends.md`).

Use keys created only for this project, with a monthly spending limit set at the provider. Only the agent container can read them. They are
removed from log lines, and never written to the archive, database or reports.
