# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""The high-level OpenSearch client (transport-agnostic)."""

import json
from collections.abc import Iterable
from typing import Any, Literal, NamedTuple

from opensearch_client.jdbc import rows_from_sql_response
from opensearch_client.result import Failure, OpensearchResult, Success
from opensearch_client.transport import REQUEST_TIMEOUT, Transport

# Default byte ceiling for one _bulk request body; batches are packed under it.
BULK_MAX_BYTES = 10_000_000


class BulkItem(NamedTuple):
    """A document's encoded NDJSON lines, plus the source kept for failure reports.

    ``payload`` is stored (not recomputed) so each document is serialized exactly
    once; ``document`` is kept because a failure reports the original source, which
    cannot be recovered from the encoded bytes.

    Attributes:
        payload (bytes): the encoded action and source lines.
        document (dict[str, Any]): the original document.
    """

    payload: bytes
    document: dict[str, Any]

    @classmethod
    def build(cls, action: str, index: str, document: dict[str, Any]) -> "BulkItem":
        """Encode one document's action + source NDJSON lines, once.

        Args:
            action (str): the bulk action, e.g. ``index``.
            index (str): the index the document is written to.
            document (dict[str, Any]): the document source.

        Returns:
            The item, with the document encoded.
        """
        meta = json.dumps({action: {"_index": index}})
        return cls(f"{meta}\n{json.dumps(document)}\n".encode(), document)


BulkBatch = list[BulkItem]


def _pack_batches(items: list[BulkItem], max_bytes: int) -> list[BulkBatch]:
    """Group items into batches whose combined payloads fit max_bytes.

    Each item's ``payload`` is already-encoded bytes, so its length is its wire
    size and no re-serialization is needed to measure it. A single item larger
    than max_bytes still goes in a batch of its own: it cannot be split further,
    and will be reported as a failure if rejected.
    """
    batches: list[BulkBatch] = []
    current: list[BulkItem] = []
    size = 0
    for item in items:
        if current and size + len(item.payload) > max_bytes:
            batches.append(current)
            current, size = [], 0
        current.append(item)
        size += len(item.payload)
    if current:
        batches.append(current)
    return batches


BulkFailure = tuple[BulkItem, dict[str, Any]]


def _tally_bulk_items(
    response: dict[str, Any],
    batch: BulkBatch,
    action: str,
    summary: dict[str, Any],
    failures: list[BulkFailure],
) -> None:
    """Fold one 200 bulk response's per-item results into the run.

    The bulk API returns 200 even when individual items fail, so each item's own
    status/error is what decides success, not the request status. A success counts
    into ``summary['indexed']``; a failed item is appended to ``failures`` (with
    its error) so the caller can retry it before recording it as failed.
    """
    results = response.get("items", [])
    for item, result in zip(batch, results, strict=False):
        outcome = result.get(action, {}) if isinstance(result, dict) else {}
        error = outcome.get("error")
        if error is None and outcome.get("status", 0) < 300:
            summary["indexed"] += 1
        else:
            failures.append((item, {"status": outcome.get("status"), "error": error}))


def _query_string(params: dict[str, Any]) -> str:
    """Render params as a URL query string (bools lowercased)."""
    parts = []
    for key, value in params.items():
        rendered_value = value
        if isinstance(value, bool):
            rendered_value = "true" if value else "false"
        parts.append(f"{key}={rendered_value}")
    return "?" + "&".join(parts) if parts else ""


class OpensearchClient:
    """Query and administer an OpenSearch cluster over a transport.

    Most operations funnel through :meth:`request`, which JSON-encodes the body
    and hands the bytes to the transport; :meth:`bulk` encodes newline-delimited
    JSON and sends it the same way. Each helper returns an
    :class:`~opensearch_client.result.OpensearchResult`.
    """

    def __init__(self, transport: Transport) -> None:
        """Initialize the client.

        Args:
            transport (Transport): how requests reach the cluster (direct, proxy,
                probe, or failover).
        """
        self._transport = transport

    # -- core -------------------------------------------------------------

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: int = REQUEST_TIMEOUT,
    ) -> OpensearchResult[Any]:
        """Send a JSON request to the cluster (the primitive most helpers build on).

        Args:
            method (str): the HTTP method, e.g. ``GET``, ``POST`` or ``PUT``.
            path (str): the OpenSearch path (no leading slash), query string
                allowed, e.g. ``my-index/_search``.
            body (dict[str, Any] | None): optional request body, encoded as JSON.
            timeout (int): request timeout in seconds; override for operations that
                can run longer than a search.

        Returns:
            The decoded response body, or a failure.
        """
        encoded = None if body is None else json.dumps(body).encode()
        return self._transport.request(method, path, encoded, timeout=timeout)

    def get(self, path: str) -> OpensearchResult[Any]:
        """GET an arbitrary OpenSearch path, e.g. ``_cat/plugins?format=json``.

        Args:
            path (str): the OpenSearch path, without a leading slash.

        Returns:
            The decoded response body, or a failure.
        """
        return self.request("GET", path)

    # -- reads ------------------------------------------------------------

    def search_raw(
        self, query: dict[str, Any], index: str
    ) -> OpensearchResult[dict[str, Any]]:
        """Run a search and return the full response (hits, aggregations, ...).

        Args:
            query (dict[str, Any]): the search body.
            index (str): the index or pattern to search.

        Returns:
            The full search response, or a failure.
        """
        return self.request("POST", f"{index}/_search", query)

    def search(self, query: dict[str, Any], index: str) -> OpensearchResult:
        """Run a search against the index, returning each hit's ``_source``.

        Args:
            query (dict[str, Any]): the search body.
            index (str): the index or pattern to search.

        Returns:
            The ``_source`` of each hit, or a failure.
        """
        res = self.search_raw(query, index)
        if not res:
            return res
        hits = res.data.get("hits", {}).get("hits", [])
        return Success([hit.get("_source", {}) for hit in hits])

    def count(self, query: dict[str, Any], index: str) -> OpensearchResult[int]:
        """Count documents matching a DSL query via the ``_count`` API.

        Args:
            query (dict[str, Any]): the query DSL.
            index (str): the index or pattern to count in.

        Returns:
            The number of matching documents, or a failure.
        """
        res = self.request("POST", f"{index}/_count", {"query": query})
        if not res:
            return res
        return Success(res.data.get("count", 0))

    def sql_raw(
        self, sql_query: str, filter_dsl: dict[str, Any] | None = None
    ) -> OpensearchResult[dict[str, Any]]:
        """Run a SQL query and return the raw jdbc response (schema + datarows).

        ``filter_dsl`` is an optional query DSL the SQL engine ANDs with the query.

        Args:
            sql_query (str): the SQL query.
            filter_dsl (dict[str, Any] | None): a query DSL to AND with the query.

        Returns:
            The raw jdbc response, or a failure.
        """
        body: dict[str, Any] = {"query": sql_query}
        if filter_dsl is not None:
            body["filter"] = filter_dsl
        return self.request("POST", "_plugins/_sql", body)

    def sql(
        self, sql_query: str, filter_dsl: dict[str, Any] | None = None
    ) -> OpensearchResult:
        """Run a SQL query against the index, returning the rows as dicts.

        Args:
            sql_query (str): the SQL query.
            filter_dsl (dict[str, Any] | None): a query DSL to AND with the query.

        Returns:
            One dict per row, or a failure.
        """
        res = self.sql_raw(sql_query, filter_dsl)
        if not res:
            return res
        return Success(rows_from_sql_response(res.data))

    def ppl(self, ppl_query: str) -> OpensearchResult[list[dict[str, Any]]]:
        """Run a PPL query against the index, returning the rows as dicts.

        Args:
            ppl_query (str): the PPL query.

        Returns:
            One dict per row, or a failure.
        """
        res = self.request("POST", "_plugins/_ppl", {"query": ppl_query})
        if not res:
            return res
        return Success(rows_from_sql_response(res.data))

    def explain(
        self, query: str, query_type: str = "sql"
    ) -> OpensearchResult[dict[str, Any]]:
        """Return the SQL execution plan (the pushed-down query DSL), unexecuted.

        Args:
            query (str): the SQL or PPL query to explain.
            query_type (str): the query language: ``sql`` or ``ppl``.

        Returns:
            The execution plan, or a failure.
        """
        return self.request(
            "POST", f"_plugins/_{query_type}/_explain", {"query": query}
        )

    def get_mapping(self, index: str) -> OpensearchResult[dict[str, Any]]:
        """Return the full mapping for the index (or pattern).

        Args:
            index (str): the index or pattern to inspect.

        Returns:
            The mapping, or a failure.
        """
        return self.request("GET", f"{index}/_mapping")

    def field_mapping(self, field: str, index: str) -> OpensearchResult[Any]:
        """Return the mapping for one or more fields (wildcards allowed) on the index.

        An empty ``mappings`` for an index means the field is not mapped there, and
        so cannot be resolved by SQL or a term filter even when it appears in a
        document's ``_source``.

        Args:
            field (str): the field name, or comma-separated names; wildcards allowed.
            index (str): the index or pattern to inspect.

        Returns:
            The field mappings, or a failure.
        """
        return self.request("GET", f"{index}/_mapping/field/{field}")

    def health(self) -> OpensearchResult[dict[str, Any]]:
        """Get the cluster health status."""
        res = self.get("_cluster/health")
        if res.ok:
            return Success(res.data)
        return res

    def opensearch_version(self) -> OpensearchResult[list[str]]:
        """Return the distinct OpenSearch versions running across the nodes.

        Returns:
            The sorted versions, or a failure.
        """
        res = self.get("_cat/nodes?h=version&format=json")
        if not res:
            return res
        return Success(sorted({node.get("version") for node in res.data}))

    def plugin_versions(self) -> OpensearchResult[dict[str, str]]:
        """Return the installed plugins mapped to their versions.

        Returns:
            The plugin versions keyed by plugin name, or a failure.
        """
        res = self.get("_cat/plugins?h=component,version&format=json")
        if not res:
            return res
        return Success({p.get("component"): p.get("version") for p in res.data})

    def get_disk_usage(self) -> OpensearchResult[dict[str, Any]]:
        """Return the disk usage of the cluster and of each data node.

        The figures come from ``_cat/allocation``. The cluster's byte counts are
        the sums of the nodes' counts, and its ``disk.percent`` is calculated
        from those sums.

        Note: A disk shared between nodes is counted for each.

        Returns:
            A ``cluster`` entry and a ``nodes`` list, each with ``disk.used``,
            ``disk.avail``, and ``disk.total`` in bytes and ``disk.percent``, or
            a failure.
        """
        res = self.get(
            "_cat/allocation?h=node,disk.used,disk.avail,disk.total,disk.percent"
            "&bytes=b&format=json"
        )
        if not res:
            return res
        nodes = []
        for row in res.data:
            # The UNASSIGNED row has no disk figures, and nor does a node that
            # hasn't reported them yet.
            if row.get("disk.total") is None:
                continue
            nodes.append(
                {
                    "node": row["node"],
                    "disk.used": int(row["disk.used"]),
                    "disk.avail": int(row["disk.avail"]),
                    "disk.total": int(row["disk.total"]),
                    "disk.percent": int(row["disk.percent"]),
                }
            )
        nodes.sort(key=lambda node: node["node"])
        used = sum(node["disk.used"] for node in nodes)
        total = sum(node["disk.total"] for node in nodes)
        cluster = {
            "disk.used": used,
            "disk.avail": sum(node["disk.avail"] for node in nodes),
            "disk.total": total,
            "disk.percent": round(100 * used / total) if total else 0,
        }
        return Success({"cluster": cluster, "nodes": nodes})

    # -- writes / admin ---------------------------------------------------

    def _send_bulk(
        self,
        items: list[BulkItem],
        max_bytes: int,
        action: str,
        summary: dict[str, Any],
    ) -> list[BulkFailure]:
        """POST one batch of NDJSON to ``_bulk``.

        Successes count into ``summary`` as they land; the items that failed this
        pass (a whole-batch failure, or a per-item error in a 200) are returned so
        the caller can retry them. A 413 is not a failure: the batch is halved and
        the halves are sent in this same pass.
        """
        failures: list[BulkFailure] = []
        queue = _pack_batches(items, max_bytes)
        while queue:
            batch = queue.pop(0)
            payload = b"".join(item.payload for item in batch)
            result = self._transport.request(
                "POST", "_bulk", payload, content_type="application/x-ndjson"
            )
            if result:
                summary["batches"] += 1
                _tally_bulk_items(result.data, batch, action, summary, failures)
            elif result.status == 413 and len(batch) > 1:
                middle = len(batch) // 2
                queue.insert(0, batch[middle:])
                queue.insert(0, batch[:middle])
            else:
                summary["batches"] += 1
                info = {"status": result.status, "reason": result.reason}
                failures.extend((item, info) for item in batch)
        return failures

    def bulk(
        self,
        documents: Iterable[dict[str, Any]],
        index: str,
        *,
        action: str = "index",
        max_bytes: int = BULK_MAX_BYTES,
        max_retries: int = 3,
    ) -> OpensearchResult[dict[str, Any]]:
        """Index many documents via the ``_bulk`` API, in byte-bounded batches.

        Documents are serialized to newline-delimited JSON and sent in batches no
        larger than ``max_bytes``. A batch rejected with 413 (too large) is halved.
        Every 200's per-item results are inspected, so a document that failed
        inside an otherwise-2xx bulk response is not trusted as written. Any failed
        document, whether from a failed batch or a per-item error, is retried up to
        ``max_retries`` times (``max_retries=0`` disables retries).

        Args:
            documents (Iterable[dict[str, Any]]): the documents to index.
            index (str): the index to write to.
            action (str): the bulk action, e.g. ``index`` or ``create``.
            max_bytes (int): the largest request body, in bytes.
            max_retries (int): how many times to resend transiently failed documents.

        Returns:
            A summary: ``indexed`` and ``failed`` document counts, the number of
            ``batches`` sent, and a ``failures`` list (each with the offending
            ``document`` and its error). The result is a ``Success`` only if every
            document was indexed; if any failed, it is a ``Failure`` whose
            ``data`` still carries the same summary for inspection.
        """
        idx = index
        pending = [BulkItem.build(action, idx, doc) for doc in documents]
        total = len(pending)
        summary: dict[str, Any] = {
            "indexed": 0,
            "failed": 0,
            "batches": 0,
            "failures": [],
        }

        failures = self._send_bulk(pending, max_bytes, action, summary)
        for _ in range(max_retries):
            if not failures:
                break
            failures = self._send_bulk(
                [item for item, _ in failures], max_bytes, action, summary
            )

        for item, info in failures:
            summary["failed"] += 1
            summary["failures"].append({**info, "document": item.document})

        if summary["failed"]:
            reason = f"{summary['failed']} of {total} documents failed to index"
            return Failure(reason, data=summary)
        return Success(summary)

    def index_document(
        self,
        document: dict[str, Any],
        index: str,
        *,
        doc_id: str | None = None,
        refresh: bool = False,
    ) -> OpensearchResult[dict[str, Any]]:
        """Index a single document.

        Without ``doc_id`` OpenSearch assigns one (``POST <index>/_doc``); with it
        the document is created or replaced at that id (``PUT <index>/_doc/<id>``).
        ``refresh=True`` makes the document immediately searchable.

        Args:
            document (dict[str, Any]): the document source.
            index (str): the index to write to.
            doc_id (str | None): the document id, or None to let OpenSearch assign one.
            refresh (bool): whether to make the document immediately searchable.

        Returns:
            The index response, or a failure.
        """
        if doc_id is not None:
            method, path = "PUT", f"{index}/_doc/{doc_id}"
        else:
            method, path = "POST", f"{index}/_doc"
        if refresh:
            path += "?refresh=true"
        return self.request(method, path, document)

    def create_index(
        self, body: dict[str, Any], index: str
    ) -> OpensearchResult[dict[str, Any]]:
        """Create an index with the given settings/mappings body (``PUT <index>``).

        Args:
            body (dict[str, Any]): the settings and mappings.
            index (str): the index to create.

        Returns:
            The create acknowledgement, or a failure.
        """
        return self.request("PUT", index, body)

    def put_mapping(
        self, mapping: dict[str, Any], index: str
    ) -> OpensearchResult[dict[str, Any]]:
        """Add or update field mappings on an existing index (``PUT <index>/_mapping``).

        OpenSearch can add new fields but cannot change an existing field's type; a
        conflicting change comes back as a failure.

        Args:
            mapping (dict[str, Any]): the mappings body, e.g.
                ``{"properties": {"source.ip": {"type": "ip"}}}``.
            index (str | None): the index (or pattern) to update; defaults to the
                configured index.

        Returns:
            The put-mapping acknowledgement.
        """
        return self.request("PUT", f"{index}/_mapping", mapping)

    def get_pipeline(self, name: str | None = None) -> OpensearchResult[dict[str, Any]]:
        """Get ingest pipelines: all of them, or one by name.

        Args:
            name (str | None): the pipeline to fetch; None fetches every pipeline
                (``GET _ingest/pipeline`` vs ``GET _ingest/pipeline/<name>``).

        Returns:
            The pipeline definitions keyed by name.
        """
        path = "_ingest/pipeline" if name is None else f"_ingest/pipeline/{name}"
        return self.request("GET", path)

    def put_pipeline(
        self, name: str, body: dict[str, Any]
    ) -> OpensearchResult[dict[str, Any]]:
        """Create or replace a named ingest pipeline (``PUT _ingest/pipeline/<name>``).

        Args:
            name (str): the pipeline name.
            body (dict[str, Any]): the pipeline definition, e.g.
                ``{"description": "...", "processors": [...]}``.

        Returns:
            The put-pipeline acknowledgement.
        """
        return self.request("PUT", f"_ingest/pipeline/{name}", body)

    def get_index_template(
        self, name: str | None = None
    ) -> OpensearchResult[dict[str, Any]]:
        """Get all composable index templates, or those matching ``name``."""
        path = "_index_template" if name is None else f"_index_template/{name}"
        return self.request("GET", path)

    def get_legacy_template(
        self, name: str | None = None
    ) -> OpensearchResult[dict[str, Any]]:
        """Get all legacy (``_template``) templates, or those matching ``name``."""
        path = "_template" if name is None else f"_template/{name}"
        return self.request("GET", path)

    def put_index_template(
        self, name: str, body: dict[str, Any]
    ) -> OpensearchResult[dict[str, Any]]:
        """Create or replace a composable index template."""
        return self.request("PUT", f"_index_template/{name}", body)

    def delete_index_template(self, name: str) -> OpensearchResult[dict[str, Any]]:
        """Delete a composable index template."""
        return self.request("DELETE", f"_index_template/{name}")

    def simulate_template(
        self, name: str, body: dict[str, Any]
    ) -> OpensearchResult[dict[str, Any]]:
        """Resolve the index configuration of putting ``body`` as template ``name``."""
        return self.request("POST", f"_index_template/_simulate/{name}", body)

    def simulate_index(
        self, index: str, *, timeout: int = 120
    ) -> OpensearchResult[dict[str, Any]]:
        """Resolve the index configuration the installed templates give ``index``."""
        # Simulate consistently exceeds the default REQUEST_TIMEOUT of 30 s.
        return self.request(
            "POST", f"_index_template/_simulate_index/{index}", timeout=timeout
        )

    def get_component_template(
        self, name: str | None = None
    ) -> OpensearchResult[dict[str, Any]]:
        """Get all component templates, or those matching ``name``."""
        path = "_component_template" if name is None else f"_component_template/{name}"
        return self.request("GET", path)

    def put_component_template(
        self, name: str, body: dict[str, Any]
    ) -> OpensearchResult[dict[str, Any]]:
        """Create or replace a component template."""
        return self.request("PUT", f"_component_template/{name}", body)

    def delete_component_template(self, name: str) -> OpensearchResult[dict[str, Any]]:
        """Delete a component template."""
        return self.request("DELETE", f"_component_template/{name}")

    def get_ism_policy(
        self, policy_id: str | None = None
    ) -> OpensearchResult[dict[str, Any]]:
        """Get all ISM policies, or one by ID.

        One policy comes with the ``_seq_no`` and ``_primary_term`` that
        :meth:`set_ism_policy` needs to update it.
        """
        path = "_plugins/_ism/policies"
        if policy_id is not None:
            path = f"{path}/{policy_id}"
        return self.request("GET", path)

    def set_ism_policy(
        self,
        policy_id: str,
        body: dict[str, Any],
        *,
        seq_no: int | None = None,
        primary_term: int | None = None,
    ) -> OpensearchResult[dict[str, Any]]:
        """Create an ISM policy, or update one read by :meth:`get_ism_policy`.

        An update must pass the ``_seq_no`` and ``_primary_term`` the policy was
        read with: OpenSearch refuses an update without them (409), and refuses
        them if the policy changed since the read.

        Args:
            policy_id: the policy ID.
            body: the policy definition, ``{"policy": {...}}``.
            seq_no: the read policy's ``_seq_no``; None to create.
            primary_term: the read policy's ``_primary_term``; None to create.
        """
        path = f"_plugins/_ism/policies/{policy_id}"
        if seq_no is not None and primary_term is not None:
            path += _query_string(
                {"if_seq_no": seq_no, "if_primary_term": primary_term}
            )
        return self.request("PUT", path, body)

    def attach_ism_policy(
        self, index: str, policy_id: str, *, force: bool = True
    ) -> OpensearchResult[dict[str, Any]]:
        """Make ISM manage the indices matching ``index`` with a stored policy.

        Wildcards are allowed in ``index``. The policy must already be stored
        (see :meth:`set_ism_policy`).

        An index with no policy gets this one, and ISM starts running it on its
        next check of the index. An index that already has a policy, this one or
        another, is moved to this policy's current version when ``force`` is True
        (the default). That move is not immediate: ISM queues it, and the index
        switches once it finishes the actions of the state it is in. With
        ``force=False`` such an index keeps its policy and is reported as failed.

        It works in three steps:

        1. Sort the matching indices into those that already have a policy and
        those that have none.
        2. The add API attaches the policy to the indices that have none.
        3. With ``force``, the change policy API moves the indices that already
           have a policy, together with any index the add API refused.

        OpenSearch reports refused indices inside a 200 response, so this returns
        a Failure listing each refused index and its reason whenever any index
        did not get the policy. Either way, ``data`` holds the response of each
        API that was called, under ``"add"`` and ``"change_policy"``.

        Args:
            index: the index or pattern whose indices get the policy.
            policy_id: the ID of the stored policy.
            force: move indices that already have a policy to this one.
        """
        status = self.request("GET", f"_plugins/_ism/explain/{index}")
        if not status:
            return Failure(f"explaining {index}: {status.reason}", status=status.status)
        unmanaged: list[str] = []
        pending: dict[str, str] = {}

        for name, entry in status.data.items():
            if not isinstance(entry, dict):
                continue
            current_policy = entry.get("index.plugins.index_state_management.policy_id")
            if current_policy:
                pending[name] = f"already has a policy {current_policy}"
            else:
                unmanaged.append(name)

        data: dict[str, Any] = {}
        body = {"policy_id": policy_id}
        if unmanaged:
            added = self.request(
                "POST", f"_plugins/_ism/add/{','.join(unmanaged)}", body
            )
            data["add"] = added.data
            if not added:
                return Failure(
                    f"adding {policy_id}: {added.reason}",
                    data=data,
                    status=added.status,
                )
            for failed in added.data.get("failed_indices", []):
                pending[failed["index_name"]] = failed["reason"]

        if force and pending:
            names = ",".join(pending)
            changed = self.request("POST", f"_plugins/_ism/change_policy/{names}", body)
            data["change_policy"] = changed.data
            if not changed:
                return Failure(
                    f"moving {names} to {policy_id}: {changed.reason}",
                    data=data,
                    status=changed.status,
                )
            pending = {}
            for failed in changed.data.get("failed_indices", []):
                pending[failed["index_name"]] = failed["reason"]

        if pending:
            return Failure(
                "; ".join(f"{n}: {r}" for n, r in pending.items()), data=data
            )
        return Success(data)

    def get_index_settings(
        self, index: str, *, flat_settings: bool = False
    ) -> OpensearchResult[dict[str, Any]]:
        """Get the settings of the indices matching ``index``.

        Args:
            index: the index or pattern to read; required, never defaulted.
            flat_settings: ask for dotted keys (``index.number_of_shards``)
                rather than nested objects, which is easier to look one
                setting up in.

        Returns:
            Each matching index name mapped to its ``{"settings": {...}}``.
        """
        path = f"{index}/_settings"
        if flat_settings:
            path += _query_string({"flat_settings": True})
        return self.request("GET", path)

    def update_index_settings(
        self, index: str, settings: dict[str, Any]
    ) -> OpensearchResult[dict[str, Any]]:
        """Update dynamic settings of an existing index (``PUT <index>/_settings``).

        Args:
            index: the index or pattern to update; required, never defaulted.
            settings: the settings, e.g. ``{"index.refresh_interval": "30s"}``.
        """
        return self.request("PUT", f"{index}/_settings", settings)

    def refresh(self, index: str) -> OpensearchResult[dict[str, Any]]:
        """Refresh an index so its recent writes become searchable.

        Args:
            index (str | None): the index or pattern to refresh; defaults to the
                client's configured index.

        Returns:
            The ``_refresh`` response (per-shard success counts).
        """
        return self.request("POST", f"{index}/_refresh")

    def delete_index(self, index: str) -> OpensearchResult[dict[str, Any]]:
        """Delete an index.

        ``index`` is required (never defaulted), so a bare call cannot delete the
        client's configured index by accident.

        Args:
            index (str): the index to delete.

        Returns:
            The delete acknowledgement.
        """
        return self.request("DELETE", index)

    def index_exists(self, index: str) -> OpensearchResult[bool]:
        """Report whether an index exists.

        Args:
            index (str): the index to test.

        Returns:
            True if the index exists, False if it does not (a 404). A non-404
            failure (e.g. an auth error) is propagated unchanged.
        """
        res = self.request("GET", index)
        if res:
            return Success(True)
        if res.status == 404:
            return Success(False)
        return res

    def ensure_index(
        self, index: str, body: dict[str, Any] | None = None
    ) -> OpensearchResult[bool]:
        """Create the index if it does not exist yet.

        Args:
            index: the index to check or create.
            body: the settings and mappings to create the index with, if needed.

        Returns:
            True if the index was created, False if it already existed, or the
            failure of the existence check or of the creation.
        """
        exists_result = self.index_exists(index)
        if not exists_result:
            return exists_result
        if exists_result.data:
            return Success(False)
        create_result = self.create_index(body or {}, index)
        if not create_result:
            error_body = create_result.data
            error = error_body.get("error") if isinstance(error_body, dict) else None
            # catch the race condition where the index was created between the check
            # and creation API call
            if (
                isinstance(error, dict)
                and error.get("type") == "resource_already_exists_exception"
            ):
                return Success(False)
            return Failure(
                create_result.reason,
                data=create_result.data,
                status=create_result.status,
            )
        return Success(True)

    def list_indices(
        self,
        pattern: str = "*",
        *,
        sort_by: Literal["name", "created"] = "name",
        descending: bool = False,
        with_docs_after: str | None = None,
        time_field: str = "@timestamp",
    ) -> OpensearchResult[list[str]]:
        """List the names of indices matching a pattern, sorted.

        Args:
            pattern (str): an index-name pattern (wildcards allowed); defaults to all.
            sort_by (str): ``name`` sorts by index name, ``created`` by the date
                each index was created.
            descending (bool): sort in descending order instead of ascending.
            with_docs_after (str | None): keep only the indices holding at least
                one document whose ``time_field`` is later than this date. It
                takes any date a range query accepts, including date math such
                as ``now-1d``. None keeps every index.
            time_field (str): the date field that ``with_docs_after`` checks.

        Returns:
            The matching index names, sorted, or a failure.
        """
        res = self.get(f"_cat/indices/{pattern}?h=index,creation.date&format=json")
        if not res:
            return res
        rows = res.data
        if with_docs_after is not None and rows:
            # Up to one bucket for each index the pattern matches.
            query = {
                "size": 0,
                "query": {"range": {time_field: {"gt": with_docs_after}}},
                "aggs": {"indices": {"terms": {"field": "_index", "size": len(rows)}}},
            }
            search_res = self.search_raw(query, pattern)
            if not search_res:
                return search_res
            buckets = search_res.data["aggregations"]["indices"]["buckets"]
            recent = {bucket["key"] for bucket in buckets}
            rows = [row for row in rows if row["index"] in recent]
        if sort_by == "created":
            rows = sorted(
                rows, key=lambda row: int(row["creation.date"]), reverse=descending
            )
        else:
            rows = sorted(rows, key=lambda row: row["index"], reverse=descending)
        return Success([row["index"] for row in rows])

    def get_alias(self, name: str) -> OpensearchResult[dict[str, Any]]:
        """Get the indices holding an alias (``GET _alias/<name>``, with wildcards)."""
        return self.request("GET", f"_alias/{name}")

    def rollover(
        self,
        alias: str,
        *,
        settings: dict[str, Any] | None = None,
        dry_run: bool = False,
        timeout: int = 120,
    ) -> OpensearchResult[dict[str, Any]]:
        """Roll the write alias over to a new index (``POST <alias>/_rollover``).

        ``settings`` apply to the new index only and override its template.
        ``dry_run=True`` reports the new index's name without creating it.
        """
        # Creating the new index takes over 30 s on staging.
        body = None if settings is None else {"settings": settings}
        path = f"{alias}/_rollover" + _query_string({"dry_run": dry_run})
        return self.request("POST", path, body, timeout)

    def reindex(
        self,
        source: str,
        dest: str,
        *,
        script: dict[str, Any] | None = None,
        wait_for_completion: bool = True,
        refresh: bool = False,
        timeout: int = REQUEST_TIMEOUT,
    ) -> OpensearchResult[dict[str, Any]]:
        """Copy documents from ``source`` into ``dest`` (``POST _reindex``).

        ``script`` optionally transforms each document as it is copied. With
        ``wait_for_completion=False`` the call returns a task id to poll (see
        :meth:`get_task`). For advanced options (a source query, a destination
        pipeline, ...) build the request with :meth:`request` directly.

        Args:
            source (str): the index to copy from.
            dest (str): the index to copy into.
            script (dict[str, Any] | None): a script that transforms each document as it
                is copied.
            wait_for_completion (bool): whether to wait, rather than return a task id.
            refresh (bool): whether to refresh the destination afterwards.
            timeout (int): request timeout in seconds.

        Returns:
            The reindex response (or task id), or a failure.
        """
        body: dict[str, Any] = {"source": {"index": source}, "dest": {"index": dest}}
        if script is not None:
            body["script"] = script
        path = "_reindex" + _query_string(
            {"wait_for_completion": wait_for_completion, "refresh": refresh}
        )
        return self.request("POST", path, body, timeout)

    def update_by_query(
        self,
        query: dict[str, Any],
        index: str,
        *,
        script: dict[str, Any] | None = None,
        conflicts: str | None = None,
        wait_for_completion: bool = True,
        refresh: bool = False,
        timeout: int = REQUEST_TIMEOUT,
    ) -> OpensearchResult[dict[str, Any]]:
        """Update documents matching ``query`` in place (``POST _update_by_query``).

        ``script`` transforms each matched document. With
        ``wait_for_completion=False`` the call returns a task id to poll (see
        :meth:`get_task`). ``conflicts="proceed"`` continues past version conflicts
        instead of aborting.

        Args:
            query (dict[str, Any]): the query DSL selecting the documents.
            index (str): the index to update.
            script (dict[str, Any] | None): a script that transforms each matched
                document.
            conflicts (str | None): ``proceed`` to continue past version conflicts.
            wait_for_completion (bool): whether to wait, rather than return a task id.
            refresh (bool): whether to refresh the index afterwards.
            timeout (int): request timeout in seconds.

        Returns:
            The update response (or task id), or a failure.
        """
        body: dict[str, Any] = {"query": query}
        if script is not None:
            body["script"] = script
        params: dict[str, Any] = {}
        if conflicts is not None:
            params["conflicts"] = conflicts
        params["wait_for_completion"] = wait_for_completion
        params["refresh"] = refresh
        path = f"{index}/_update_by_query" + _query_string(params)
        return self.request("POST", path, body, timeout)

    def get_task(self, task_id: str) -> OpensearchResult[dict[str, Any]]:
        """Return a task document by id (``GET _tasks/<task_id>``).

        Args:
            task_id (str): the task to fetch.

        Returns:
            The task document, or a failure.
        """
        return self.request("GET", f"_tasks/{task_id}")
