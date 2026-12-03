import json
from collections import defaultdict
from uuid import uuid4

from .batches import active_category_enrichment, as_iso, transaction
from .enrichment import (
    BSR_FIELDS,
    MARKERS,
    ORGANIC_SCORES,
    SOURCE_SCORES,
    EnrichmentConflict,
    _options,
    _pending_lookups,
    enrichment_query_dates,
    has_bsr_details,
    keep_existing_main_bsr,
    require_enrichment_sources,
    saved_bsr_patches,
)
from .storage import json_value, public_run


CANDIDATES = """
    FROM workbench_batch_run_hits h JOIN workbench_runs r ON r.id = h.run_id
    WHERE h.batch_id = %s AND h.category_id = %s AND r.kind = 'screen'
      AND r.status IN ('succeeded', 'partial')
      AND JSON_UNQUOTE(JSON_EXTRACT(r.request_json, '$.screenMode')) = 'preliminary'
"""
SNAPSHOT_FIELDS = {
    "orders": ("sales",),
    "bsr": BSR_FIELDS,
    "traffic": (*SOURCE_SCORES, "total", "priorTotal", "organicRatio", "priorOrganicRatio", "organicKeywords", "adKeywords"),
    "productInfo": ("productInfo",),
    "trafficSources": ("windows", "trafficSources"),
}


def _known(row, kind):
    if kind == "bsr":
        return has_bsr_details(row)
    if (row.get("enrichment") or {}).get(MARKERS[kind]):
        return True
    if kind == "orders":
        return row.get("sales") is not None
    if kind == "traffic":
        return all(row.get(key) is not None for key in ORGANIC_SCORES)
    if kind == "productInfo":
        return bool(row.get("productInfo"))
    return bool(row.get("windows") and row.get("trafficSources"))


def _merge(target, patch):
    patch = keep_existing_main_bsr(target, patch)
    markers = {**(target.get("enrichment") or {}), **patch.get("enrichment", {})}
    target.update(patch, enrichment=markers)


def _copy_field(row, kind, observed_at):
    patch = {name: row.get(name) for name in SNAPSHOT_FIELDS[kind] if kind != "bsr" or name in row}
    marker = MARKERS[kind]
    patch["enrichment"] = {marker: (row.get("enrichment") or {}).get(marker) or observed_at}
    return patch


def _with_source_period(target, patch, source, observed_at):
    # Keep the source breakdown paired with the two periods it describes.
    if any(source.get(key) != target.get(key) for key in SOURCE_SCORES):
        traffic = _copy_field(source, "traffic", observed_at)
        traffic["enrichment"].update(patch["enrichment"])
        return {**patch, **traffic}
    return patch


def _manual_active(cursor, batch_id, node_id):
    cursor.execute("""
        SELECT EXISTS (
            SELECT 1 FROM workbench_batch_runs br
            JOIN workbench_run_amazon_scopes s ON s.run_id = br.run_id
            JOIN workbench_runs p ON p.id = br.run_id
            JOIN workbench_runs c ON c.id = JSON_UNQUOTE(JSON_EXTRACT(p.response_json, '$.latestEnrichmentRunId'))
            WHERE br.batch_id = %s AND s.node_id = %s AND c.status IN ('queued', 'running')
        ) AS active
    """, (batch_id, node_id))
    return bool(cursor.fetchone()["active"])


def _require_category(cursor, batch_id, node_id, *, lock=False):
    sql = "SELECT country, category_json FROM workbench_batch_amazon_nodes WHERE batch_id = %s AND node_id = %s"
    cursor.execute(sql + (" FOR UPDATE" if lock else ""), (batch_id, node_id))
    category = cursor.fetchone()
    if category is None:
        raise LookupError("该类目尚未加入此批次。")
    return category


class CategoryEnrichment:
    def __init__(self, database, enrichment):
        self.database = database
        self.enrichment = enrichment

    def status(self, batch_id, node_id):
        with transaction(self.database) as cursor:
            _require_category(cursor, batch_id, node_id)
            cursor.execute("SELECT COUNT(DISTINCT h.asin) AS candidates " + CANDIDATES, (batch_id, node_id))
            candidate_count = cursor.fetchone()["candidates"]
            cursor.execute("""
                SELECT r.* FROM workbench_category_enrichments e JOIN workbench_runs r ON r.id = e.run_id
                WHERE e.batch_id = %s AND e.node_id = %s
            """, (batch_id, node_id))
            run = cursor.fetchone()
            return {"run": public_run(run) if run else None, "candidateCount": candidate_count,
                    "selectedEnrichmentActive": _manual_active(cursor, batch_id, node_id)}

    def _write(self, cursor, patches):
        for parent_id, rows in sorted(patches.items()):
            self.enrichment.write_rows(cursor, parent_id, rows)

    def create(self, batch_id, node_id, options, *, rest_available, mcp_available):
        options = _options(options)
        if options["categoryPath"]:
            raise ValueError("亚马逊类目路径请使用「补查勾选商品」。取消勾选类目路径后，可补查全部初筛商品。")
        with transaction(self.database) as cursor:
            category = _require_category(cursor, batch_id, node_id, lock=True)
            if active_category_enrichment(cursor, batch_id, node_id) or _manual_active(cursor, batch_id, node_id):
                raise EnrichmentConflict("当前类目已有补查正在进行，请等待完成。")
            cursor.execute("""
                SELECT 1 FROM workbench_batch_runs br
                JOIN workbench_run_amazon_scopes s ON s.run_id = br.run_id
                JOIN workbench_runs r ON r.id = br.run_id
                WHERE br.batch_id = %s AND s.node_id = %s AND r.status IN ('queued', 'running') LIMIT 1
            """, (batch_id, node_id))
            if cursor.fetchone():
                raise EnrichmentConflict("当前类目正在初筛或续跑，完成后可补查全部初筛商品。")
            cursor.execute("SELECT h.asin, h.run_id, h.snapshot_json, r.created_at " + CANDIDATES +
                           " ORDER BY h.matched_at DESC, h.run_id DESC, h.asin", (batch_id, node_id))
            records = cursor.fetchall()
            if not records:
                return None, None

            plan = CategoryPlan.from_records(records)
            cached = plan.seed(options)
            pending = _pending_lookups(plan.products, plan.products, options)
            needed = set().union(*pending.values())
            cached_bsr = saved_bsr_patches(cursor, category["country"], pending["bsr"],
                                          {asin: tuple(row for _, row, _ in plan.occurrences[asin])
                                           for asin in pending["bsr"]},
                                          (row["run_id"] for row in records), batch_id=batch_id, node_id=node_id)
            require_enrichment_sources(category["country"], pending, rest_available=rest_available,
                                        mcp_available=mcp_available, cached_bsr=cached_bsr)
            self._write(cursor, cached)
            if not needed:
                return None, None

            run_id = uuid4().hex
            payload = {"scope": "category", "batchId": batch_id, "amazonCategoryId": node_id, "fieldStatusTracking": 1,
                       "parentRunId": records[0]["run_id"], "country": category["country"], "options": options,
                       "asins": [asin for asin in plan.products if asin in needed], "pending": pending,
                       "sourceRunIds": list(dict.fromkeys(row["run_id"] for row in records if row["asin"] in needed)),
                       **enrichment_query_dates(pending, plan.products, plan.observed_at)}
            if cached_bsr:
                payload["cachedBsr"] = cached_bsr
            category_name = (json.loads(category["category_json"]) or {}).get("name") or node_id
            title = f"类目批量补查 · {category_name} · {len(needed)} 个 ASIN"[:160]
            cursor.execute("""
                INSERT INTO workbench_runs (id, kind, title, status, items, completed, credits, request_json)
                VALUES (%s, 'enrichment', %s, 'queued', %s, 0, 0, %s)
            """, (run_id, title, len(needed), json_value(payload)))
            cursor.execute("INSERT INTO workbench_enrichment_state (run_id) VALUES (%s)", (run_id,))
            cursor.execute("""
                INSERT INTO workbench_category_enrichments (batch_id, node_id, run_id) VALUES (%s, %s, %s)
                ON DUPLICATE KEY UPDATE run_id = VALUES(run_id)
            """, (batch_id, node_id, run_id))
            return run_id, (payload, plan)

    def restore(self, run):
        payload = self.enrichment.restore(run)
        run_ids = payload.get("sourceRunIds")
        if not run_ids or not payload.get("batchId") or not payload.get("amazonCategoryId"):
            raise ValueError("缺少可恢复的亚马逊类目补查范围。")
        asins = payload["asins"]
        run_params = ", ".join(["%s"] * len(run_ids))
        asin_params = ", ".join(["%s"] * len(asins))
        with transaction(self.database) as cursor:
            cursor.execute("SELECT h.asin, h.run_id, h.snapshot_json, r.created_at " + CANDIDATES +
                           f" AND h.run_id IN ({run_params}) AND h.asin IN ({asin_params})"
                           " ORDER BY h.matched_at DESC, h.run_id DESC, h.asin",
                           (payload["batchId"], payload["amazonCategoryId"], *run_ids, *asins))
            plan = CategoryPlan.from_records(cursor.fetchall())
        if set(asins) != plan.products.keys():
            raise LookupError("部分原始初筛商品已不存在，无法安全恢复补查。")
        plan.seed(payload["options"], fill_occurrences=False)
        return payload, plan

    def execute(self, run_id, job, usage, *, lookup_category, prior=None):
        payload, plan = job

        def save_rows(kind, patches):
            by_parent = plan.distribute(kind, patches, payload["options"])
            if by_parent:
                with transaction(self.database) as cursor:
                    self._write(cursor, by_parent)

        self.enrichment.execute(run_id, payload, usage, lookup_category=lookup_category,
                                products=plan.products, save_rows=save_rows, observed_at=plan.observed_at, prior=prior)


class CategoryPlan:
    def __init__(self, occurrences):
        self.occurrences = occurrences
        self.products = {asin: dict(records[0][1]) for asin, records in occurrences.items()}
        self.observed_at = {asin: records[0][2] for asin, records in occurrences.items()}

    @classmethod
    def from_records(cls, records):
        occurrences = defaultdict(list)
        for row in records:
            occurrences[row["asin"]].append((row["run_id"], json.loads(row["snapshot_json"]),
                                             as_iso(row["created_at"])))
        return cls(occurrences)

    def seed(self, options, *, fill_occurrences=True):
        by_parent = defaultdict(dict)
        for asin, records in self.occurrences.items():
            product = self.products[asin]
            for kind in SNAPSHOT_FIELDS:
                if not options[kind] and not (kind == "traffic" and options["trafficSources"]):
                    continue
                donor = next(((row, date) for _, row, date in records if _known(row, kind)), None)
                if donor is None:
                    continue
                source, observed_at = donor
                patch = _copy_field(source, kind, observed_at)
                summary = (_with_source_period(product, patch, source, observed_at)
                           if kind == "trafficSources" else patch)
                _merge(product, summary)
                if not options[kind] or not fill_occurrences:
                    continue
                for parent_id, row, _ in records:
                    if _known(row, kind):
                        continue
                    copy = (_with_source_period(row, patch, source, observed_at)
                            if kind == "trafficSources" else patch)
                    self._add_patch(by_parent, parent_id, asin, row, copy)
        return by_parent

    @staticmethod
    def _add_patch(by_parent, parent_id, asin, row, patch):
        existing = by_parent[parent_id].setdefault(asin, {})
        _merge(existing, patch)
        _merge(row, patch)

    def distribute(self, kind, patches, options):
        by_parent = defaultdict(dict)
        for asin, patch in patches.items():
            for parent_id, row, _ in self.occurrences[asin]:
                needs_source_scores = (kind == "traffic" and options["trafficSources"] and
                                       not _known(row, "trafficSources") and
                                       any(row.get(key) is None for key in SOURCE_SCORES))
                if _known(row, kind) and not needs_source_scores:
                    continue
                copy = (_with_source_period(row, patch, self.products[asin], self.observed_at[asin])
                        if kind == "trafficSources" else patch)
                self._add_patch(by_parent, parent_id, asin, row, copy)
        return by_parent
