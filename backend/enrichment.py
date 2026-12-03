import json
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from uuid import uuid4

from .batches import active_category_enrichment, as_iso, normalize_asins, transaction
from .enrichment_outcomes import read_field_outcomes, write_field_outcomes
from .enrichment_recovery import EnrichmentJournal
from .screening import (
    _entity_map,
    _number,
    _read,
    _read_amazon_category,
    _read_daily_positions,
    _scope_counts,
    _Stopped,
    _traffic_details,
    amazon_category_ids,
    apply_traffic_snapshot,
    bsr_fields,
)
from .storage import json_value
from .xiyou import EnrichmentCancelled


MAX_ENRICHMENT_ASINS = 100
MARKERS = {
    "orders": "ordersAt",
    "bsr": "bsrAt",
    "categoryPath": "categoryPathAt",
    "traffic": "trafficAt",
    "productInfo": "productInfoAt",
    "trafficSources": "trafficSourcesAt",
}
FIELDS = {"title": "title", "currency": "currency", "smallPicUrl": "imageUrl",
          "bigPicUrl": "largeImageUrl", "amazonUrl": "amazonUrl"}
ORGANIC_SCORES = ("organicScore", "priorOrganicScore")
SOURCE_SCORES = (*ORGANIC_SCORES, "advertising", "priorAdvertising")
FIELD_OUTCOME_STATES = ("available", "noData", "failed", "unconfirmed", "skipped")
MAIN_BSR_FIELDS = ("bsr", "bsrCategory", "bsrDate")
BSR_FIELDS = (*MAIN_BSR_FIELDS, "smallBsr", "smallBsrCategory", "smallBsrCategoryId",
              "smallBsrDate", "smallBsrRanks")


class EnrichmentConflict(Exception):
    pass


class EnrichmentUnavailable(Exception):
    pass


def _options(value):
    if (not isinstance(value, dict) or value.keys() - MARKERS.keys() or
            any(type(enabled) is not bool for enabled in value.values())):
        raise ValueError("请选择有效的补查项目。")
    if value.get("trafficSources"):
        raise ValueError("选品补查仅支持两期流量汇总，请选择其他补查项目。")
    options = {name: value.get(name, False) for name in MARKERS}
    if not any(options.values()):
        raise ValueError("请至少勾选一项补查项目。")
    return options


def _matched_rows(response):
    return {row["asin"]: row for row in response.get("rows", [])
            if isinstance(row, dict) and row.get("matched") is True and row.get("asin")}


def _timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _product_info(entity):
    details = {key: entity[source] for source, key in FIELDS.items()
               if isinstance(entity.get(source), str) and entity[source]}
    for key in ("price", "stars", "ratings"):
        if (value := _number(entity.get(key))) is not None:
            details[key] = value
    return details


def has_bsr_details(row):
    small_ranks = row.get("smallBsrRanks")
    return isinstance(small_ranks, list) and (row.get("bsr") is not None or bool(small_ranks))


def keep_existing_main_bsr(row, patch):
    if "smallBsrRanks" in patch and row.get("bsr") is not None:
        return {key: value for key, value in patch.items() if key not in MAIN_BSR_FIELDS}
    return patch


def _bsr_request(country, asin, reference):
    end = reference - timedelta(days=1)
    return {"asin": asin, "country": country, "startDate": (end - timedelta(days=9)).isoformat(),
            "endDate": end.isoformat()}


def saved_bsr_patches(cursor, country, asins, sources, parent_ids, *, batch_id=None, node_id=None):
    """Upgrade previously saved ranks only from their matching successful raw results."""
    anchors = {}
    for asin in asins:
        ranks = {(row["bsr"], row["bsrDate"]) for row in sources[asin]
                 if isinstance(row.get("bsr"), int) and row["bsr"] > 0 and isinstance(row.get("bsrDate"), str)}
        if ranks:
            anchors[asin] = ranks
    if not anchors:
        return {}

    ids = tuple(dict.fromkeys(parent_ids))
    placeholders = ", ".join(["%s"] * len(ids))
    scope = f"JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.parentRunId')) IN ({placeholders})"
    params = (country, *ids)
    if batch_id and node_id:
        scope += " OR (JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.batchId')) = %s " \
                 "AND JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.amazonCategoryId')) = %s)"
        params += (batch_id, node_id)
    cursor.execute("""
        SELECT id, request_json FROM workbench_runs
        WHERE kind = 'enrichment' AND status NOT IN ('queued', 'running')
          AND JSON_UNQUOTE(JSON_EXTRACT(request_json, '$.country')) = %s
          AND JSON_LENGTH(JSON_EXTRACT(request_json, '$.pending.bsr')) > 0
          AND (""" + scope + ") ORDER BY created_at DESC, id DESC", params)
    runs = cursor.fetchall()
    patches = {}
    for run in runs:
        request = json.loads(run["request_json"])
        try:
            reference = date.fromisoformat(request.get("referenceDate", ""))
        except (ValueError, TypeError):
            continue
        planned = (request.get("pending") or {}).get("bsr") or ()
        keys = {EnrichmentJournal.key("asin-bsr-daily", _bsr_request(country, asin, reference)): asin
                for asin in planned if asin in anchors and asin not in patches}
        if not keys:
            continue
        placeholders = ", ".join(["%s"] * len(keys))
        cursor.execute("""
            SELECT call_key, result_json FROM workbench_enrichment_calls
            WHERE run_id = %s AND state = 'saved' AND call_key IN (""" + placeholders + ")",
                       (run["id"], *keys))
        for call in cursor.fetchall():
            asin = keys[call["call_key"]]
            result = json.loads(call["result_json"] or "{}")
            data = result.get("data")
            if not result.get("ok") or not isinstance(data, dict):
                continue
            if "categoryTree" not in data and isinstance(data.get("data"), dict):
                data = data["data"]
            if data.get("asin", asin) != asin or data.get("country", country) != country:
                continue
            patch = bsr_fields(data, node_id)
            if (patch.get("bsr"), patch.get("bsrDate")) in anchors[asin]:
                patches[asin] = patch
    return patches


def _pending_lookups(asins, products, options):
    pending = {name: [] for name in MARKERS}
    for asin in asins:
        row = products[asin]
        saved = row.get("enrichment") or {}
        if options["orders"] and not saved.get("ordersAt") and row.get("sales") is None:
            pending["orders"].append(asin)
        if options["bsr"] and not has_bsr_details(row):
            pending["bsr"].append(asin)
        category_known = (
            row.get("amazonScopeStatus") in ("verified", "outside") and
            amazon_category_ids(row.get("amazonCategoryIds"))
        )
        if options["categoryPath"] and not saved.get("categoryPathAt") and not category_known:
            pending["categoryPath"].append(asin)
        need_sources = options["trafficSources"] and not saved.get("trafficSourcesAt")
        need_traffic = options["traffic"] and not saved.get("trafficAt")
        if need_sources:
            pending["trafficSources"].append(asin)
            need_traffic = need_traffic or any(row.get(key) is None for key in SOURCE_SCORES)
        if need_traffic:
            pending["traffic"].append(asin)
        if options["productInfo"] and not saved.get("productInfoAt"):
            pending["productInfo"].append(asin)
    return pending


def enrichment_query_dates(pending, products, observed_at):
    reference = datetime.now(timezone.utc).date().isoformat()
    dates = {}
    for asin in pending["trafficSources"]:
        stamp = (products[asin].get("enrichment") or {}).get("trafficAt") or observed_at[asin]
        dates[asin] = datetime.fromisoformat(stamp).date().isoformat()
    return {"referenceDate": reference, "trafficSourceDates": dates}


def require_enrichment_sources(country, pending, *, rest_available, mcp_available, cached_bsr=()):
    remote_bsr = set(pending["bsr"]) - set(cached_bsr)
    if not rest_available and (remote_bsr or any(asins for name, asins in pending.items()
                                                 if name not in ("categoryPath", "bsr"))):
        raise EnrichmentUnavailable("补查所选数据需要配置西柚 API Key。")
    if not mcp_available and pending["categoryPath"]:
        raise EnrichmentUnavailable("补查亚马逊类目路径需要配置西柚 MCP Token。")
    if remote_bsr and country in {"AU", "SA", "AE"}:
        raise ValueError("西柚的类目 BSR 历史接口暂不支持所选站点。")


def _category_values(lookup, country, asin, node_id):
    details = {}

    def read_ids(country, asin):
        details.update(lookup(country, asin))
        return details.get("ids")

    ids, error = _read_amazon_category(read_ids, country, asin)
    if not ids:
        return {"amazonScopeStatus": "unknown"}, error or "西柚未返回可核验的亚马逊前台类目路径。"
    scope = "unknown" if not node_id else "verified" if node_id in ids else "outside"
    return {
        "amazonCategoryIds": ids,
        "amazonCategoryPath": details.get("path") or [{"id": identifier} for identifier in ids],
        "amazonScopeStatus": scope,
    }, None


class EnrichmentStore:
    def __init__(self, database):
        self.database = database

    def create(self, parent_run_id, asins, options, *, rest_available=True, mcp_available=True):
        if not isinstance(asins, list) or not 1 <= len(asins) <= MAX_ENRICHMENT_ASINS:
            raise ValueError(f"每次请选择 1 至 {MAX_ENRICHMENT_ASINS} 个初筛通过的 ASIN。")
        asins, options = normalize_asins(asins), _options(options)
        with transaction(self.database) as cursor:
            cursor.execute("""
                SELECT request_json, response_json, status, created_at FROM workbench_runs
                WHERE id = %s AND kind = 'screen' FOR UPDATE
            """, (parent_run_id,))
            parent = cursor.fetchone()
            if not parent:
                raise LookupError("没有找到该类目初筛记录。")
            request = json.loads(parent["request_json"])
            if (request.get("screenMode") != "preliminary" or
                    parent["status"] not in {"succeeded", "partial"} or not parent["response_json"]):
                raise ValueError("请先完成类目初筛，再从通过的商品中选择补查。")
            response = json.loads(parent["response_json"])
            products = _matched_rows(response)
            if any(asin not in products for asin in asins):
                raise ValueError("只能补查这次初筛中已通过的商品。")
            latest = response.get("latestEnrichmentRunId")
            if latest:
                cursor.execute("SELECT status FROM workbench_runs WHERE id = %s", (latest,))
                active = cursor.fetchone()
                if active and active["status"] in {"queued", "running"}:
                    raise EnrichmentConflict("这次初筛已有补查正在进行，请等待完成。")

            cursor.execute("""
                SELECT b.country, br.batch_id, s.node_id FROM workbench_batch_runs br
                JOIN workbench_batches b ON b.id = br.batch_id
                LEFT JOIN workbench_run_amazon_scopes s ON s.run_id = br.run_id WHERE br.run_id = %s
            """, (parent_run_id,))
            batch = cursor.fetchone()
            if not batch:
                raise LookupError("没有找到该类目初筛所属的批次。")
            if batch["node_id"] and active_category_enrichment(cursor, batch["batch_id"], batch["node_id"]):
                raise EnrichmentConflict("当前类目正在批量补查，请等待完成。")
            country = batch["country"]
            pending = _pending_lookups(asins, products, options)
            needed = set().union(*pending.values())
            if not needed:
                return None, None
            node_ids = amazon_category_ids([(request.get("amazonCategory") or {}).get("id")])
            node_id = node_ids[0] if node_ids else None
            cached_bsr = saved_bsr_patches(cursor, country, pending["bsr"],
                                          {asin: (products[asin],) for asin in pending["bsr"]},
                                          (parent_run_id,), batch_id=batch["batch_id"], node_id=node_id)
            require_enrichment_sources(country, pending, rest_available=rest_available, mcp_available=mcp_available,
                                       cached_bsr=cached_bsr)
            run_id = uuid4().hex
            payload = {"parentRunId": parent_run_id, "country": country, "options": options, "fieldStatusTracking": 1,
                       "asins": [asin for asin in asins if asin in needed], "pending": pending,
                       **enrichment_query_dates(pending, products, dict.fromkeys(asins, as_iso(parent["created_at"])))}
            if node_id:
                payload["amazonCategoryId"] = node_id
            if cached_bsr:
                payload["cachedBsr"] = cached_bsr
            cursor.execute("""
                INSERT INTO workbench_runs (id, kind, title, status, items, completed, credits, request_json)
                VALUES (%s, 'enrichment', %s, 'queued', %s, 0, 0, %s)
            """, (run_id, f"{country} 商品补查 · {len(needed)} 个 ASIN", len(needed), json_value(payload)))
            cursor.execute("INSERT INTO workbench_enrichment_state (run_id) VALUES (%s)", (run_id,))
            response["latestEnrichmentRunId"] = run_id
            cursor.execute("""
                UPDATE workbench_runs SET response_json = %s, updated_at = updated_at WHERE id = %s
            """, (json_value(response), parent_run_id))
        return run_id, payload

    def restore(self, run):
        payload = run.get("request")
        if not isinstance(payload, dict) or not all(payload.get(key) for key in (
            "parentRunId", "country", "asins", "pending", "referenceDate",
        )):
            raise ValueError("缺少可恢复的原始补查计划。")
        if payload.get("scope") != "category":
            parent = self.database.get_run(payload["parentRunId"])
            if not parent or not set(payload["asins"]).issubset(_matched_rows(parent.get("data") or {})):
                raise LookupError("原初筛记录缺少待补查商品，无法安全恢复。")
        return payload

    def decorate_parent(self, run):
        if not isinstance(run.get("data"), dict) or not run["data"].get("latestEnrichmentRunId"):
            return run
        with self.database.session() as cursor:
            cursor.execute("""
                SELECT p.response_json, c.id AS runId, c.status, c.credits, c.completed, c.items,
                    c.error, c.created_at, c.updated_at, c.response_json AS enrichment_json
                FROM workbench_runs p JOIN workbench_runs c
                    ON c.id = JSON_UNQUOTE(JSON_EXTRACT(p.response_json, '$.latestEnrichmentRunId'))
                WHERE p.id = %s AND c.kind = 'enrichment'
            """, (run["id"],))
            current = cursor.fetchone()
        if current is None:
            return run
        data = json.loads(current.pop("response_json"))
        details = json.loads(current.pop("enrichment_json") or "{}")
        for key in ("stage", "stageProgress", "timing", "counts", "errors", "errorCount"):
            current[key] = details.get(key)
        if "fieldSummary" in details:
            current["fieldSummary"] = details["fieldSummary"]
        current["createdAt"] = as_iso(current.pop("created_at"))
        current["updatedAt"] = as_iso(current.pop("updated_at"))
        return {**run, "data": {**data, "enrichment": current}}

    def _save_rows(self, parent_run_id, patches, *, update_scope=False):
        with transaction(self.database) as cursor:
            return self.write_rows(cursor, parent_run_id, patches, update_scope=update_scope)

    @staticmethod
    def write_rows(cursor, parent_run_id, patches, *, update_scope=False):
        cursor.execute("""
            SELECT request_json, response_json FROM workbench_runs WHERE id = %s AND kind = 'screen' FOR UPDATE
        """, (parent_run_id,))
        parent = cursor.fetchone()
        if not parent:
            raise LookupError("没有找到原初筛记录。")
        response = json.loads(parent["response_json"])
        products = _matched_rows(response)
        snapshots = []
        for asin, patch in patches.items():
            row = products[asin]
            patch = keep_existing_main_bsr(row, patch)
            saved = {**(row.get("enrichment") or {}), **patch["enrichment"]}
            row.update(patch, enrichment=saved)
            snapshots.append((json_value(row), parent_run_id, asin))
        if update_scope and (request := json.loads(parent["request_json"])).get("discoveryOnly") is True:
            node_id = (request.get("amazonCategory") or {}).get("id")
            if node_id:
                scope = _scope_counts(products.values(), node_id)
                response["amazonScope"] = scope
                cursor.execute("UPDATE workbench_run_amazon_scopes SET checked = %s WHERE run_id = %s",
                               (scope["checked"], parent_run_id))
        cursor.execute("""
            UPDATE workbench_runs SET response_json = %s, updated_at = updated_at WHERE id = %s
        """, (json_value(response), parent_run_id))
        cursor.executemany("""
            UPDATE workbench_batch_run_hits SET snapshot_json = %s WHERE run_id = %s AND asin = %s
        """, snapshots)
        cursor.executemany("""
            UPDATE workbench_batch_selections SET snapshot_json = %s WHERE run_id = %s AND asin = %s
        """, snapshots)
        return {asin: products[asin] for asin in patches}

    def execute(self, run_id, payload, tracked_client, *, lookup_category=None,
                products=None, save_rows=None, observed_at=None, prior=None):
        country, parent_id, pending = (payload[key] for key in ("country", "parentRunId", "pending"))
        reference = date.fromisoformat(payload["referenceDate"]) if payload.get("referenceDate") else datetime.now(timezone.utc).date()
        source_dates = payload.get("trafficSourceDates", {})
        refreshed_source_dates = {}
        screen_created_at = None
        if products is None:
            original = self.database.get_run(parent_id)
            products = _matched_rows(original["data"])
            screen_created_at = original["createdAt"]
        observed_at = observed_at or {}
        previous_data = (prior or {}).get("data") or {}
        current_tracking = payload.get("fieldStatusTracking") == 1
        track_fields = current_tracking or bool(prior is not None and payload.get("referenceDate"))
        upgrading_outcomes = track_fields and not current_tracking and "fieldSummary" not in previous_data
        field_summary = {field: {**dict.fromkeys(FIELD_OUTCOME_STATES, 0), "total": len(asins), "pending": len(asins)}
                         for field, asins in pending.items() if asins}
        field_outcomes = read_field_outcomes(self.database, run_id) if track_fields and prior is not None else {}
        unsaved_outcomes = {}
        for (field, _), (outcome, _) in field_outcomes.items():
            field_summary[field][outcome] += 1
            field_summary[field]["pending"] -= 1
        remaining = {}
        for asins in pending.values():
            for asin in asins:
                remaining[asin] = remaining.get(asin, 0) + 1
        counts = dict.fromkeys(MARKERS, 0)
        errors = []
        error_count = 0
        saved_partial = False
        stage = "补查商品"
        stage_progress = None
        stage_started = None
        previous_progress = previous_data.get("stageProgress") or {}
        previous_timing = previous_data.get("timing") or {}
        previous_stages = previous_timing.get("stages") or {}
        previous_counts = previous_data.get("counts") or {}
        stage_positions = {field: position for position, field in enumerate(MARKERS)}
        previous_position = (stage_positions.get(previous_progress.get("field"), -1), previous_progress.get("processed", 0))
        timing = {
            "startedAt": previous_timing.get("startedAt") or _timestamp(), "endedAt": None,
            "stages": {field: {"total": len(pending.get(field, [])),
                               "processed": previous_stages.get(field, {}).get("processed", 0),
                               "elapsedSeconds": previous_stages.get(field, {}).get("elapsedSeconds", 0)}
                       for field in MARKERS},
        }

        def complete_count():
            return len(payload["asins"]) - len(remaining)

        def record_stage_time(now):
            if stage_progress is not None:
                field = stage_progress["field"]
                recorded = timing["stages"][field]
                recorded["processed"] = max(recorded["processed"], stage_progress["processed"])
                previous_elapsed = previous_stages.get(field, {}).get("elapsedSeconds", 0)
                if stage_positions[field] >= previous_position[0]:
                    recorded["elapsedSeconds"] = round(previous_elapsed + now - stage_started, 3)

        def report(**changes):
            record_stage_time(monotonic())
            if unsaved_outcomes:
                write_field_outcomes(self.database, run_id, unsaved_outcomes)
                unsaved_outcomes.clear()
            current_position = ((stage_positions[stage_progress["field"]], stage_progress["processed"])
                                if stage_progress is not None else (-1, 0))
            if not changes and current_position < previous_position:
                return
            completed = complete_count()
            if prior is not None and (not changes or changes.get("status") == "cancelled"):
                completed = max(completed, prior.get("completed") or 0)
            visible_progress, visible_counts = stage_progress, counts
            if prior is not None and changes.get("status") == "cancelled":
                visible_counts = {field: max(count, previous_counts.get(field, 0)) for field, count in counts.items()}
                if current_position < previous_position:
                    visible_progress = {**previous_progress, "currentStart": None, "currentEnd": None}
                    visible_progress.pop("currentAsin", None)
            data = {"stage": stage, "stageProgress": visible_progress, "timing": timing,
                    "counts": visible_counts, "errors": errors, "errorCount": error_count}
            if track_fields and (not upgrading_outcomes or current_position >= previous_position):
                data["fieldSummary"] = field_summary
            self.database.update_run(run_id, completed=completed, response_json=data, **changes)

        def start_stage(field, label):
            nonlocal stage, stage_progress, stage_started
            asins = pending.get(field, [])
            if asins:
                now = monotonic()
                record_stage_time(now)
                stage = label
                stage_progress = {"field": field, "total": len(asins), "processed": 0,
                                  "currentStart": None, "currentEnd": None}
                stage_started = now
            return asins

        def start_lookup(offset, count=1, asin=None):
            stage_progress.update(currentStart=offset + 1, currentEnd=offset + count)
            if asin is not None:
                stage_progress["currentAsin"] = asin
            report()

        def clear_lookup():
            if stage_progress is not None:
                stage_progress.update(currentStart=None, currentEnd=None)
                stage_progress.pop("currentAsin", None)

        def finish_lookup(count=1):
            stage_progress["processed"] += count
            clear_lookup()

        def note(asin, kind, message):
            nonlocal error_count
            error_count += 1
            if save_rows is None or len(errors) < MAX_ENRICHMENT_ASINS:
                errors.append({"asin": asin, "kind": kind, "message": message})

        def record_outcome(field, asin, outcome, message=None):
            if not track_fields:
                return
            key = field, asin
            previous = field_outcomes.get(key)
            value = outcome, str(message)[:500] if message else None
            if value == previous:
                return
            summary = field_summary[field]
            summary[previous[0] if previous else "pending"] -= 1
            summary[outcome] += 1
            field_outcomes[key] = value
            unsaved_outcomes[key] = value

        def note_lookup(asin, kind, message, *, fallback="noData"):
            note(asin, kind, message)
            record_outcome(kind, asin, getattr(message, "outcome", fallback), message)

        def save(kind, patches, completed=None, *, received_at=None):
            nonlocal saved_partial
            if patches:
                now = received_at or _timestamp()
                completed = patches.keys() if completed is None else completed
                updates = {}
                for asin, patch in patches.items():
                    marker = MARKERS[kind]
                    product = products[asin]
                    recorded_at = (product.get("enrichment") or {}).get(marker) if prior is not None else None
                    missing_source_scores = (kind == "traffic" and asin in source_dates and
                                             any(product.get(key) is None for key in SOURCE_SCORES) and
                                             all(patch.get(key) is not None for key in SOURCE_SCORES))
                    upgrading_bsr = kind == "bsr" and not has_bsr_details(product) and "smallBsrRanks" in patch
                    if recorded_at and not (missing_source_scores or upgrading_bsr):
                        continue
                    updates[asin] = {**patch, "enrichment": {marker: now} if asin in completed else {}}
                if updates and save_rows is None:
                    products.update(self._save_rows(parent_id, updates, update_scope=kind == "categoryPath"))
                elif updates:
                    save_rows(kind, updates)
                    for asin, patch in updates.items():
                        product = products[asin]
                        patch = keep_existing_main_bsr(product, patch)
                        saved = {**(product.get("enrichment") or {}), **patch["enrichment"]}
                        product.update(patch, enrichment=saved)
                for asin in completed:
                    if kind == "trafficSources" and track_fields and not any(
                        value is not None for period in patches[asin]["trafficSources"].values()
                        for value in period.values()
                    ):
                        note_lookup(asin, kind, "两期日期已对齐，西柚未返回可用的分来源得分。")
                        saved_partial = True
                        continue
                    record_outcome(kind, asin, "available")
                    remaining[asin] -= 1
                    if remaining[asin] == 0:
                        del remaining[asin]
                    counts[kind] += 1
                saved_partial |= len(completed) < len(patches)

        patch_kind = None
        buffered_patches = {}
        buffered_complete = set()
        last_flush = monotonic()

        def flush_individual(*, force=False):
            nonlocal patch_kind, last_flush
            if patch_kind is None:
                return
            if not force and save_rows is not None and len(buffered_patches) < 20 and monotonic() - last_flush < 3:
                return
            save(patch_kind, buffered_patches, buffered_complete)
            buffered_patches.clear()
            buffered_complete.clear()
            patch_kind = None
            last_flush = monotonic()
            report()

        def save_individual(kind, asin, patch=None, *, completed=True):
            nonlocal patch_kind
            patch_kind = kind
            if patch is not None:
                buffered_patches[asin] = patch
                if completed:
                    buffered_complete.add(asin)
            flush_individual()

        def product_entities(asins):
            return {"entities": [{"asin": asin, "country": country} for asin in asins]}

        def order_entities(asins):
            return {"asins": asins, "country": country}

        def batch_details(kind, label, endpoint, build, missing, payload_factory=product_entities):
            asins = start_stage(kind, label)
            for offset in range(0, len(asins), MAX_ENRICHMENT_ASINS):
                chunk = asins[offset:offset + MAX_ENRICHMENT_ASINS]
                start_lookup(offset, len(chunk), chunk[0] if len(chunk) == 1 else None)
                data, error = _read(tracked_client, endpoint, payload_factory(chunk))
                received_at = getattr(tracked_client, "received_at", None) if kind == "traffic" else None
                finish_lookup(len(chunk))
                entities = _entity_map(data, country)
                patches = {}
                completed = set()
                for asin in chunk:
                    entity = entities.get(asin)
                    patch = build(entity) if entity is not None else None
                    if not patch:
                        note_lookup(asin, kind, error or missing)
                        continue
                    if kind == "traffic" and any(patch.get(key) is None for key in ORGANIC_SCORES):
                        note_lookup(asin, kind, "西柚只返回了部分流量数据，可重新补查两期得分。")
                        if not (products[asin].get("enrichment") or {}).get("trafficAt"):
                            patches[asin] = patch
                        continue
                    patches[asin] = patch
                    completed.add(asin)
                    if kind == "traffic" and asin in source_dates and all(patch.get(key) is not None for key in SOURCE_SCORES):
                        refreshed_source_dates[asin] = (datetime.fromisoformat(received_at).date() if received_at else reference).isoformat()
                save(kind, patches, completed, received_at=received_at)
                report()

        def traffic_values(entity):
            patch = {}
            apply_traffic_snapshot(patch, entity)
            return patch if any(patch.get(key) is not None for key in SOURCE_SCORES) else None

        def product_values(entity):
            info = _product_info(entity)
            return {"productInfo": info} if info else None

        def order_values(entity):
            orders = _number(entity.get("orders"))
            return {"sales": orders} if isinstance(orders, int) and orders >= 0 else None

        if previous_position[0] >= 0:
            self.database.update_run(run_id, status="running", error=None)
        else:
            report(status="running", error=None)
        stop_reason = None
        cancelled = False
        try:
            batch_details("orders", "补查近 30 天订单量", "asin-orders", order_values,
                          "西柚未返回可用的近 30 天订单量。", order_entities)
            cached_bsr = payload.get("cachedBsr") or {}
            for offset, asin in enumerate(start_stage("bsr", "补查大类和小类 BSR")):
                if getattr(tracked_client, "cancel_requested", False):
                    raise EnrichmentCancelled()
                start_lookup(offset, asin=asin)
                error = None
                patch = cached_bsr.get(asin)
                if patch is None:
                    data, error = _read(tracked_client, "asin-bsr-daily", _bsr_request(country, asin, reference))
                    patch = bsr_fields(data, payload.get("amazonCategoryId"))
                finish_lookup()
                if not has_bsr_details({**products[asin], **patch}) or "smallBsrRanks" not in patch:
                    note_lookup(asin, "bsr", error or "西柚未返回可明确识别的大类或小类 BSR。")
                    save_individual("bsr", asin)
                else:
                    save_individual("bsr", asin, patch)
            flush_individual(force=True)
            for offset, asin in enumerate(start_stage("categoryPath", "补查亚马逊类目路径")):
                if lookup_category is None:
                    raise _Stopped("补查亚马逊类目路径需要配置西柚 MCP Token。")
                start_lookup(offset, asin=asin)
                patch, error = _category_values(lookup_category, country, asin, payload.get("amazonCategoryId"))
                finish_lookup()
                if error:
                    note_lookup(asin, "categoryPath", error)
                save_individual("categoryPath", asin, patch, completed=error is None)
            flush_individual(force=True)
            batch_details("traffic", "补查两期流量", "asin-traffic", traffic_values, "西柚未返回可用的两期流量。")
            batch_details("productInfo", "补查商品基础信息", "asin-info", product_values, "西柚未返回可用的商品基础信息。")
            for offset, asin in enumerate(start_stage("trafficSources", "补查分来源流量")):
                row = products[asin]
                if any(row.get(key) is None for key in SOURCE_SCORES):
                    note_lookup(asin, "trafficSources", "缺少用于核对周期的两期自然或广告得分。", fallback="skipped")
                    finish_lookup()
                    continue
                source_date = refreshed_source_dates.get(asin) or source_dates.get(asin)
                if source_date is None:
                    queried_at = (row.get("enrichment") or {}).get("trafficAt") or observed_at.get(asin) or screen_created_at
                    if not queried_at:
                        note_lookup(asin, "trafficSources", "缺少用于核对周期的两期流量查询日期。", fallback="skipped")
                        finish_lookup()
                        continue
                    source_date = datetime.fromisoformat(queried_at).date().isoformat()
                end = date.fromisoformat(source_date) - timedelta(days=1)
                start_lookup(offset, asin=asin)
                daily, error, _ = _read_daily_positions(tracked_client, country, asin, end)
                finish_lookup()
                windows, sources = _traffic_details(row, daily)
                if windows is None:
                    note_lookup(asin, "trafficSources", error or "日趋势无法唯一对齐两期流量的日期。")
                    save_individual("trafficSources", asin)
                    continue
                save_individual("trafficSources", asin, {"windows": windows, "trafficSources": sources})
        except EnrichmentCancelled:
            cancelled = True
        except _Stopped as error:
            stop_reason = str(error)
            note(None, None, stop_reason)
            if stage_progress is not None and stage_progress["currentStart"] is not None:
                field = stage_progress["field"]
                first, last = stage_progress["currentStart"] - 1, stage_progress["currentEnd"]
                for asin in pending[field][first:last]:
                    record_outcome(field, asin, "failed", stop_reason)
        finally:
            clear_lookup()
            flush_individual(force=True)

        if cancelled or (complete_count() < len(payload["asins"]) and tracked_client.cancel_requested):
            status, stage = "cancelled", "已手动终止补查"
            stop_reason = "已手动终止补查，已取得的数据和消耗记录已保存。"
        elif complete_count() == len(payload["asins"]):
            status, stage = "succeeded", "补查完成"
        elif saved_partial or any(counts.values()):
            status, stage = "partial", "补查部分完成"
        else:
            status, stage = "failed", "补查未完成"
        reason = stop_reason or (errors[0]["message"] if errors else None)
        timing["endedAt"] = _timestamp()
        report(status=status, error=reason[:1200] if reason else None)
