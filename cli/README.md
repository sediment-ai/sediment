# sediment-cli

Sediment links model calls and developer decisions to Git commits
and CI results on your infrastructure. Use `sediment` to run the server,
capture work, compare models and export training data.

**Joining a team?** [Connect your agent](https://github.com/sediment-ai/sediment/blob/main/docs/capture/local.md)
with the server version, HTTPS URL and capture token from your operator.

## Install

With Python 3.12, run `pipx install sediment-cli` or `uv tool install sediment-cli`.
In a virtual environment, use `pip install sediment-cli`.

For a local server, install `libpq openssl@3` with Homebrew or
`git ca-certificates libpq5 libxml2 libzstd1 liblz4-1 zlib1g` with `apt-get`.
The [quickstart installer](https://github.com/sediment-ai/sediment/blob/main/docs/quickstart.md)
sets up these dependencies and the CLI together.

## Try it locally

Run `sediment server`. The first run downloads PostgreSQL.
After `Application startup complete.`, open a second terminal.

```sh
sediment login http://127.0.0.1:8000
sediment demo
```

The demo stores a synthetic call and decision without installing hooks.
This is a local operator login. Team capture credentials can't read Facts.
For help from a coding agent, give it the output of `sediment guide`.

[Documentation](https://docs.sediment.so) · [Source and issues](https://github.com/sediment-ai/sediment)

Copyright (C) 2026 PAULSEN'S LLC. [AGPL-3.0-or-later](https://github.com/sediment-ai/sediment/blob/main/LICENSE).
