# Find a package

From the repository root, run the search helper with Python 3.11 or later.
It prints suggestions and never installs anything.

```console
$ python3 apt/scripts/package-search.py "local AI" --category admin
1. cx-llm (admin)  CX Linux local LLM runtime support
2. cx-model-tiny (admin)  CX Linux tiny LLM model package
3. cx-model-base (admin)  CX Linux base LLM model package
```

The default catalog is built from the binary stanzas in
`packages/*/debian/control`. The source stanza's section is inherited when
a binary stanza omits it. Searching for `cx-gpu-backend`, for example,
finds both the AMD and NVIDIA providers.

## Search a larger catalog

Use `--apt` for the host's current `apt-cache dumpavail` output. Example
results on Ubuntu depend on the configured repositories and cache contents.

```console
$ python3 apt/scripts/package-search.py --apt "I want to install a web server" --limit 3
1. nginx (web)  small, powerful, scalable web/proxy server
2. apache2 (web)  Apache HTTP Server
3. caddy (httpd)  Fast, lightweight web server with automatic HTTPS

$ python3 apt/scripts/package-search.py --apt postgress --limit 2
Did you mean: postgresql?
1. postgresql (database)  object-relational SQL database (supported version)
2. postgis (misc)  Geographic objects support for PostgreSQL
```

For offline use, pass one or more uncompressed or gzip-compressed indexes.

```bash
python3 apt/scripts/package-search.py --index Packages.gz --index local/Packages "text editor"
python3 apt/scripts/package-search.py --index Packages.gz --category web --json ngnix
```

* Section filtering is case-insensitive and drops a component prefix such as
  `contrib/`. The first matching stanza for each name wins.
* Exact names and direct virtual providers come first, followed by ordered
  synonyms, spelling suggestions and optional model matches. Providers of
  aliases, related names and summary matches follow. Ties go by name.
* The offline path strips common request words, looks up tasks such as
  `edit photos`, `web browser` or `c++ compiler`, and tries close spellings
  with Python's `difflib`. A match is always drawn from the selected catalog.
* `--limit` defaults to 10. `--json` returns an object with a nullable
  `suggestion` and a `results` array. Each result contains `name`, `section`,
  `summary` and `provides`. Exit codes are 0 for results or history, 1 for
  no matches, and 2 for invalid arguments or a read/write failure.

## Optional local model

If Ollama is already running locally with a suitable model downloaded, try:

```bash
python3 apt/scripts/package-search.py --apt --model qwen2.5-coder:7b "convert WAV recordings to mp3"
```

Only `--model` sends the query to the Ollama API at `127.0.0.1:11434`.
Choose a locally hosted model if you need to work offline. The script
requests up to five binary names as JSON. Unknown packages and invalid
names are ignored. If the model is unavailable, times out or returns an
invalid response, the script warns on stderr and runs the offline search.

## Optional history

```bash
python3 apt/scripts/package-search.py --history ./search.log "local AI"
python3 apt/scripts/package-search.py --history ./search.log cx-core
python3 apt/scripts/package-search.py --history ./search.log --limit 2 --json
# ["cx-core", "local AI"]
```

History is off by default. Use a dedicated file. Queries are stored in
plain text, including searches with no hits. The helper creates a new
file with mode 0600 on Linux. Use `--history` without a query to read it
newest first. Remove the file to clear the history.

Run `python3 tests/test_package_search.py` to test without APT or Ollama.
