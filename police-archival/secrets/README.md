For an API backend, place that provider's key here on one line:

- `secrets/openai_api_key` for `--llm-provider openai --llm-backend api`
- `secrets/anthropic_api_key` for `--llm-provider anthropic --llm-backend api`

You need only the one you use. Each is mounted into its own broker container and nowhere else.
Everything here except this file is ignored by Git. On a Linux host, make the file readable by uid
10005 and nobody else: `chown 10005 openai_api_key && chmod 0400 openai_api_key`.

CLI backends need no file here. They use a login stored in a dedicated Docker volume.
