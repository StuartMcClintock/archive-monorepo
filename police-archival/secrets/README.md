For an API backend, place that provider's key here on one line:

- `secrets/openai_api_key` for `--llm-provider openai --llm-backend api`
- `secrets/anthropic_api_key` for `--llm-provider anthropic --llm-backend api`

You need only the one you use. To search for missing websites, the finder needs a key for a web search:

`secrets/brave_api_key`, `tavily_api_key`, `exa_api_key`, `youcom_api_key` or `serper_api_key`. One is enough, but Docker
needs all five files, so create them empty first:

```sh
(cd secrets && touch {brave,tavily,exa,youcom,serper}_api_key)
```

Each is mounted into the one container that uses it and nowhere else.
Everything here except this file is ignored by Git. On a Linux host, make the file readable by uid
10005 and nobody else: `chown 10005 openai_api_key && chmod 0400 openai_api_key`.

CLI backends need no file here. They use a login stored in a dedicated Docker volume.
