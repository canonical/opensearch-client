# Changelog

## Unreleased

### Added

- `OpensearchClient.get_disk_usage` and `os-cli cluster disk-usage` report the
  disk usage of the cluster and of each data node.
- `--format table` prints aligned columns.

## 0.1.3 - 2026-12-17

### Added

- `OpensearchLogHandler`, a `logging` handler that indexes log records in
  OpenSearch. `ECSLogFormatter` formats the records as ECS documents, and
  `ECSLogContextFilter` adds the host and service they come from.
- ISM policy management in the library (`get_ism_policy`, `set_ism_policy`,
  `attach_ism_policy`) and in `os-cli cluster` (`ism-policy`, `set ism-policy`).
- `OpensearchClient.get_alias` and `os-cli index alias` show the indices that
  hold an alias.
- `OpensearchClient.health` and `os-cli cluster health` report the cluster's
  health.
- `OpensearchClient.list_indices` takes options to sort by creation date, sort
  in descending order, and keep only the indices with a document newer than a
  date.

### Changed

- The package is renamed from `osclient` to `opensearch_client`, and the command
  from `osclient` to `os-cli`.
- `OpensearchClient` no longer has a default index. Its index-specific methods
  take a required `index` argument.

## 0.1.2 - 2026-10-07

### Added

- Index template management in the library and `osclient cluster`: get, set,
  delete, and simulate composable and component templates, and get legacy
  templates. Deletes are a dry run unless `--apply`, and refuse a name with a
  wildcard or a comma.
- `osclient index rollover` rolls an alias over to a new index. It's a dry run
  unless `--apply`, and `--settings` overrides the new index's settings.
- `osclient index mapping` prints the whole mapping when no field is given.

## 0.1.1 - 2026-07-29

### Added

- `--format` prints results as YAML, JSON, CSV, or TSV.
- Arguments that take a query or a document read `-` as stdin and `@PATH` as a
  file.
- `--since` and `--until` limit queries and searches to a time window.
- `OpensearchClient.bulk` and `osclient index bulk` write many documents through
  the `_bulk` API.
- `osclient query dsl` runs a raw DSL query.
- `osclient index` commands: `create`, `set mapping`, `refresh`, `exists`,
  `list`, and `delete`. `delete` is a dry run unless `--apply`.
- `osclient cluster pipeline` and `osclient cluster set pipeline` show and set
  ingest pipelines.
- `osclient triage restore` undoes the eliminations of one triage layer, or of
  every layer from one onward. It's a dry run unless `--apply`.
- The global `--insecure` option skips TLS certificate verification.

### Changed

- The `osclient query` options became commands: `--sql` and `--ppl` are now
  `query sql` and `query ppl`, `--search` is now `search`, `--mapping` is now
  `index mapping`, and `--versions` is now `cluster versions`.

## 0.1.0 - 2026-07-20

### Added

- A Python library that queries an OpenSearch cluster directly, or through an
  OpenSearch Dashboards console proxy as a fallback. Every call returns an
  `OpensearchResult` rather than raising.
- The `osclient` command-line tool, with `query` (SQL, PPL, and term queries)
  and `triage` (a layered threat hunt) subcommands.
