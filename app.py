import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from itertools import count
from time import sleep

import pymysql
from flask import Flask, abort, g, jsonify, request, send_file, send_from_directory

from backend.amazon_taxonomy import AmazonTaxonomy, MAX_XML_BYTES, TaxonomyError
from backend.auth import register_auth
from backend.batches import BatchStore, ScreenResumeConflict
from backend.category_filters import DEFAULT_CANDIDATE_LIMIT, DISCOVERY_LIMITS
from backend.category_enrichment import CategoryEnrichment
from backend.config import ROOT, local_values, mysql_config, workbench_state_dir
from backend.credits import CreditStatus
from backend.deployment import configure_ingress
from backend.discovery import DiscoveryError, XiyouDiscovery
from backend.enrichment import EnrichmentConflict, EnrichmentStore, EnrichmentUnavailable
from backend.enrichment_outcomes import FIELDS, OUTCOMES, field_details, field_summary
from backend.enrichment_recovery import EnrichmentJournal, rate_wait, recoverable_enrichments, remaining_wait
from backend.result_traffic import KIND as RESULT_TRAFFIC_KIND, ResultTraffic, result_job_progress
from backend.screening import COUNTRIES, resume_amazon_scope, screen_candidates, validate_screen_request
from backend.selection_excel import EXCEL_MIME, make_selection_xlsx
from backend.selection_export import make_selection_csv
from backend.selection_filters import parse_selection_filters
from backend.sellersprite_sellers import SellerSpriteError, SellerSpriteSellers
from backend.storage import Database, describe_error
from backend.xiyou import EnrichmentCancelled, XiyouClient, check_enrichment_cancelled, rest_rate_limit_delay


MAX_WAITING_JOBS = 5
REST_MAX_BACKOFF = 60
PUBLIC_AUTH_PATHS = frozenset({"/api/auth/session", "/api/auth/setup", "/api/auth/login", "/api/auth/logout"})
SELECTION_RUN_KINDS = ("screen", "enrichment", RESULT_TRAFFIC_KIND)
SELECTOR_ENDPOINTS = frozenset({
    "status", "credits_status", "refresh_credits",
    "api_batches", "create_batch", "api_batch", "rename_batch", "bind_amazon_category", "api_category_filters",
    "amazon_categories", "amazon_coverage", "browse_categories", "api_batch_hits",
    "api_batch_hit_runs", "start_screen", "start_screen_resume", "api_runs", "api_run",
    "start_enrichment", "api_category_enrichment", "api_enrichment_field", "cancel_enrichment",
    "select_products", "api_selections", "export_selections", "export_selections_xlsx", "start_result_traffic",
    "get_result_traffic", "stop_result_traffic", "save_result_seller", "lookup_result_sellers",
})


def create_app(database=None, client=None, discovery=None, taxonomy=None, credits=None):
    config = local_values()
    catalog = json.loads((ROOT / "data" / "catalog.json").read_text(encoding="utf-8-sig"))
    endpoints = {endpoint["id"]: endpoint for endpoint in catalog}
    database = database if database is not None else Database(mysql_config(config))
    batches = BatchStore(database)
    enrichment = EnrichmentStore(database)
    result_traffic = ResultTraffic(database)
    seller_provider = SellerSpriteSellers(config.get("SELLERSPRITE_MCP_KEY", ""))
    seller_lookup_lock = threading.Lock()
    category_enrichment = CategoryEnrichment(database, enrichment)
    client = client if client is not None else XiyouClient(config.get("XYDC_API_KEY", ""), endpoints)
    mcp = discovery if discovery is not None else XiyouDiscovery(config.get("XYDC_MCP_TOKEN", ""))
    amazon = taxonomy if taxonomy is not None else AmazonTaxonomy(cache_dir=workbench_state_dir(config) / "amazon-taxonomy")
    app = Flask(__name__, static_folder=str(ROOT / "public"), static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = MAX_XML_BYTES + 1024 * 1024
    app.json.ensure_ascii = False
    app.extensions["workbench_db"] = database
    setup_code_required, setup_code = configure_ingress(app, config)
    auth = register_auth(app, database, setup_code_required=setup_code_required, setup_code=setup_code)
    credit_status = credits if credits is not None else CreditStatus(mcp)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screening")
    job_lock = threading.Lock()
    pending_jobs = {}
    job_waits = {}
    enrichment_jobs = {}

    def set_job_wait(run_id, wait):
        with job_lock:
            if wait is None:
                job_waits.pop(run_id, None)
            else:
                job_waits[run_id] = wait

    def observe_mcp_wait(run_id):
        reporter = getattr(mcp, "report_rate_wait", None)
        if reporter is None:
            return nullcontext()

        return reporter(lambda wait: set_job_wait(run_id, wait))

    def release_screen_job(run_id):
        with job_lock:
            job_waits.pop(run_id, None)
            pending_jobs.pop(run_id, None)
            enrichment_jobs.pop(run_id, None)

    def enrichment_activity(run_id):
        with job_lock:
            job = enrichment_jobs.get(run_id)
            wait = job_waits.get(run_id)
            if job and job[0].is_set():
                return {"cancelRequested": True}
        if wait is None:
            wait = EnrichmentJournal(database, run_id).saved_wait()
        return {"rateWait": wait} if wait is not None else {}

    def tracked_category_lookup(usage, *, persist):
        def lookup(country, asin):
            check_enrichment_cancelled(usage.stop_event)
            if usage.journal is not None:
                return recoverable_category_lookup(usage, country, asin)
            try:
                match = mcp.asin_amazon_category(country, asin)
            except DiscoveryError as error:
                usage.record_credits(error.credits, uncertain=error.status >= 500, persist=persist)
                raise
            usage.record_credits(match["credits"], uncertain=match["credits"] is None, persist=persist)
            return match

        return lookup

    def recoverable_category_lookup(usage, country, asin):
        journal = usage.journal
        key = journal.key("mcp:asin-amazon-category", {"country": country, "asin": asin})
        state, saved = journal.read(key)
        if state == "unconfirmed":
            raise DiscoveryError("中断前的类目路径请求结果和计费待核对。", 409, reason="EnrichmentUnconfirmed")
        if state == "saved":
            if "error" in saved:
                raise DiscoveryError(**saved["error"])
            return saved["match"]
        retry = getattr(mcp, "enrichment_retry", None)
        previous_wait = saved if state == "retry" else None
        if retry:
            context = retry(usage.stop_event, before_attempt=lambda: journal.begin(key), previous_wait=previous_wait,
                            on_retry=lambda delay, attempt, credits: journal.defer(
                                key, rate_wait(delay, attempt, "mcp"), credits))
        else:
            journal.begin(key)
            context = nullcontext()
        try:
            with context:
                match = mcp.asin_amazon_category(country, asin)
        except DiscoveryError as error:
            journal.save(key, {"error": {"message": str(error), "status": error.status,
                         "reason": error.reason, "retry_after": error.retry_after}}, error.credits,
                         uncertain=error.credits is None and error.status >= 500)
            raise
        journal.save(key, {"match": match}, match["credits"], uncertain=match["credits"] is None)
        return match

    def category_verifier(usage, *, persist):
        lookup = tracked_category_lookup(usage, persist=persist)
        return lambda country, asin: lookup(country, asin)["ids"]

    @app.before_request
    def check_request_size():
        if request.path != "/api/amazon/taxonomy/import" and (request.content_length or 0) > 2 * 1024 * 1024:
            abort(413)

    @app.before_request
    def require_api_access():
        if not request.path.startswith("/api/"):
            return
        # Keep the authorized MySQL workspace pinned until the request is finished.
        if request.endpoint == "configure_database":
            g.authorized_database_config = database.config
        else:
            lease = database.lease()
            lease.__enter__()
            g.auth_database_lease = lease
        if request.path in PUBLIC_AUTH_PATHS:
            return
        user = auth.current_user()
        if user is None:
            return jsonify(error="请先登录工作台。"), 401
        if user["role"] != "admin" and not (
                user["role"] == "selector" and request.endpoint in SELECTOR_ENDPOINTS):
            return jsonify(error="当前角色没有此操作权限。"), 403

    @app.teardown_request
    def release_api_database(unused):
        lease = g.pop("auth_database_lease", None)
        if lease is not None:
            lease.__exit__(None, None, None)

    def is_selector():
        return auth.current_user()["role"] == "selector"

    @app.after_request
    def set_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(pymysql.MySQLError)
    def database_error(error):
        return jsonify(error=describe_error(error)), 503

    @app.errorhandler(ValueError)
    def input_error(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(TaxonomyError)
    def taxonomy_error(error):
        return jsonify(error=str(error)), error.status

    @app.errorhandler(400)
    def malformed_request(unused):
        return jsonify(error="请求格式无效。"), 400

    @app.errorhandler(403)
    def forbidden_request(unused):
        return jsonify(error="请通过工作台的访问地址打开页面。"), 403

    @app.errorhandler(413)
    def large_request(unused):
        return jsonify(error="请求内容太大，请分批提交。"), 413

    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/api/status")
    def status():
        connection = database.status()
        if is_selector():
            return jsonify(database={"ok": connection["ok"]}, apiKeyConfigured=bool(client.api_key),
                           mcpConfigured=mcp.configured)
        return jsonify(database=connection, apiKeyConfigured=bool(client.api_key), mcpConfigured=mcp.configured,
                       endpointCount=len(catalog))

    @app.get("/api/credits/status")
    def credits_status():
        return jsonify(credit_status.status())

    @app.post("/api/credits/refresh")
    def refresh_credits():
        return jsonify(credit_status.refresh())

    @app.post("/api/settings/mysql")
    def configure_database():
        payload = get_request_json()
        with job_lock:
            if database.config is not g.authorized_database_config:
                return jsonify(error="工作区连接已切换，请重新登录。"), 401
            if pending_jobs:
                return jsonify(error="请等待当前选品任务完成后再切换数据库。"), 409
            database.configure(payload, payload.get("createDatabase") is True)
            recover_enrichment_locked()
            return jsonify(database=database.status())

    @app.get("/api/catalog")
    def api_catalog():
        return jsonify(endpoints=catalog)

    @app.post("/api/call")
    def api_call():
        body = get_request_json()
        endpoint_id = body.get("endpointId")
        if not isinstance(endpoint_id, str) or endpoint_id not in endpoints:
            return jsonify(error="请从接口目录选择要调用的接口。"), 400
        payload = body.get("payload")
        if not isinstance(payload, dict):
            return jsonify(error="接口参数应为一个 JSON 对象。"), 400
        if not client.api_key:
            return jsonify(error="服务端缺少西柚 API Key。"), 503
        get_safe_payload(payload, client.api_key)
        with database.lease():
            run_id = database.new_run("api", endpoints[endpoint_id]["name"],
                                      {"endpointId": endpoint_id, "payload": payload})
            database.update_run(run_id, status="running")
            result = client.call(endpoint_id, payload)
            database.update_run(run_id, status="succeeded" if result["ok"] else "failed",
                                credits=result["credits"], trace_id=limit_text(result["traceId"], 160),
                                error=limit_text(result.get("error"), 1200), response_json=result["data"])
        return jsonify(**result, runId=run_id)

    @app.get("/api/runs")
    def api_runs():
        limit = request.args.get("limit", default=80, type=int)
        kinds = SELECTION_RUN_KINDS if is_selector() else None
        return jsonify(runs=database.list_runs(min(200, max(1, limit)), kinds=kinds))

    @app.get("/api/runs/<run_id>")
    def api_run(run_id):
        if not is_id(run_id):
            return jsonify(error="没有找到该运行记录。"), 404
        with database.lease():
            run = database.get_run(run_id)
            if run and is_selector() and run["kind"] not in SELECTION_RUN_KINDS:
                run = None
            if run and run["kind"] == "screen":
                run = batches.decorate_run(enrichment.decorate_parent(run))
                child = (run["data"] or {}).get("enrichment")
                if child:
                    if child.get("fieldSummary") is None:
                        record = database.get_run(child["runId"])
                        if record:
                            child["fieldSummary"] = field_summary(record)
                    child.update(EnrichmentJournal(database, child["runId"]).progress())
                    if child["status"] in {"queued", "running"}:
                        child.update(enrichment_activity(child["runId"]))
            if run and run["kind"] == "enrichment":
                decorate_enrichment(run)
            elif run and run["status"] == "running":
                with job_lock:
                    wait = job_waits.get(run_id)
                if wait is not None:
                    run["data"] = {**(run["data"] or {}), "rateWait": wait}
        return jsonify(run=run) if run else (jsonify(error="没有找到该运行记录。"), 404)

    def decorate_enrichment(run, *, category=False):
        summary = field_summary(run)
        progress = EnrichmentJournal(database, run["id"]).progress()
        if progress or summary:
            run["data"] = {**(run["data"] or {}), **progress, "fieldSummary": summary}
        if run["status"] in {"queued", "running"}:
            activity = enrichment_activity(run["id"])
            if category or activity.get("cancelRequested"):
                run.update(activity)
            elif activity:
                run["data"] = {**(run["data"] or {}), **activity}

    @app.get("/api/runs/<run_id>/fields/<field>")
    def api_enrichment_field(run_id, field):
        if not is_id(run_id) or field not in FIELDS or field == "trafficSources":
            return jsonify(error="没有找到该补查项目。"), 404
        status = request.args.get("status") or None
        if status is not None and status not in OUTCOMES:
            raise ValueError("请选择有效的补查状态。")
        query = request.args.get("q", "").strip().upper()[:40]
        page = max(1, request.args.get("page", 1, type=int))
        with database.lease():
            run = database.get_run(run_id)
            if not run or run["kind"] != "enrichment":
                return jsonify(error="没有找到该补查任务。"), 404
            return jsonify(field_details(database, run, field, status=status, query=query, page=page))

    @app.post("/api/runs/<run_id>/cancel")
    def cancel_enrichment(run_id):
        if not is_id(run_id):
            return jsonify(error="没有找到该补查任务。"), 404
        with job_lock, database.lease():
            run = database.get_run(run_id)
            if not run or run["kind"] != "enrichment":
                return jsonify(error="没有找到该补查任务。"), 404
            if run["status"] not in {"queued", "running"}:
                return jsonify(run=run)
            job = enrichment_jobs.get(run_id)
            if job is None:
                return jsonify(error="该补查当前不在后台运行。"), 409
            stop_event, future = job
            journal = EnrichmentJournal(database, run_id)
            journal.request_cancel()
            stop_event.set()
            if future.cancel():
                journal.finish_cancelled()
                enrichment_jobs.pop(run_id)
                pending_jobs.pop(run_id, None)
                return jsonify(run=database.get_run(run_id))
            return jsonify(run={**run, "cancelRequested": True}), 202

    def execute_enrichment(run_id, payload, stop_event, *, whole_category=False, prior=None):
        try:
            with database.lease(), observe_mcp_wait(run_id):
                journal = EnrichmentJournal(database, run_id)
                usage = TrackedClient(client, database, run_id, stop_event=stop_event, journal=journal,
                                      on_rate_wait=lambda wait: set_job_wait(run_id, wait))
                store = category_enrichment if whole_category else enrichment
                if prior is not None:
                    payload = store.restore(prior)
                store.execute(run_id, payload, usage, lookup_category=tracked_category_lookup(usage, persist=True),
                              prior=prior)
        except Exception as error:
            app.logger.error("Enrichment job %s failed (%s)", run_id, type(error).__name__)
            try:
                message = describe_error(error) if isinstance(error, pymysql.MySQLError) else "补查运行失败，可在运行记录中查看。"
                database.update_run(run_id, status="failed", error=message)
            except pymysql.MySQLError:
                app.logger.error("Could not save failed enrichment job %s", run_id)
        finally:
            release_screen_job(run_id)

    def submit_enrichment(run_id, payload=None, *, whole_category=False, prior=None):
        stop_event = threading.Event()
        pending_jobs[run_id] = None
        future = executor.submit(execute_enrichment, run_id, payload, stop_event, whole_category=whole_category,
                                 prior=prior)
        enrichment_jobs[run_id] = stop_event, future

    def recover_enrichment_locked():
        for run_id in recoverable_enrichments(database, exclude=pending_jobs):
            prior = database.get_run(run_id)
            submit_enrichment(run_id, whole_category=prior["request"].get("scope") == "category", prior=prior)
        for run_id in result_traffic.recoverable(pending_jobs):
            submit_result_traffic(run_id)

    def recover_enrichment():
        with job_lock, database.lease():
            database.mark_interrupted(exclude=pending_jobs)
            recover_enrichment_locked()

    app.extensions["recover_enrichment"] = recover_enrichment

    @app.post("/api/runs/<parent_run_id>/enrichment")
    def start_enrichment(parent_run_id):
        if not is_id(parent_run_id):
            return jsonify(error="请指定有效的初筛运行。"), 400
        body = get_request_json()
        try:
            with job_lock, database.lease():
                if len(pending_jobs) >= MAX_WAITING_JOBS:
                    return jsonify(error="任务队列已满，请等待已有任务完成。"), 409
                run_id, payload = enrichment.create(parent_run_id, body.get("asins"), body.get("options"),
                    rest_available=bool(client.api_key), mcp_available=mcp.configured)
                if run_id is None:
                    return jsonify(runId=None, cached=True)
                submit_enrichment(run_id, payload)
        except EnrichmentConflict as error:
            return jsonify(error=str(error)), 409
        except EnrichmentUnavailable as error:
            return jsonify(error=str(error)), 503
        except LookupError as error:
            return jsonify(error=str(error)), 404
        return jsonify(runId=run_id), 202

    @app.route("/api/batches/<batch_id>/amazon-categories/<node_id>/enrichment", methods=["GET", "POST"])
    def api_category_enrichment(batch_id, node_id):
        if not is_id(batch_id) or not is_node_id(node_id):
            raise ValueError("请指定有效的批次和前台类目。")
        try:
            if request.method == "GET":
                result = category_enrichment.status(batch_id, node_id)
                run = result["run"]
                if run:
                    decorate_enrichment(run, category=True)
                return jsonify(result)
            body = get_request_json()
            with job_lock, database.lease():
                if len(pending_jobs) >= MAX_WAITING_JOBS:
                    return jsonify(error="任务队列已满，请等待已有任务完成。"), 409
                run_id, job = category_enrichment.create(batch_id, node_id, body.get("options"),
                    rest_available=bool(client.api_key), mcp_available=mcp.configured)
                if run_id is None:
                    return jsonify(runId=None, cached=True)
                submit_enrichment(run_id, job, whole_category=True)
            return jsonify(runId=run_id, items=len(job[0]["asins"])), 202
        except EnrichmentConflict as error:
            return jsonify(error=str(error)), 409
        except EnrichmentUnavailable as error:
            return jsonify(error=str(error)), 503
        except LookupError as error:
            return jsonify(error=str(error)), 404

    @app.get("/api/batches")
    def api_batches():
        return jsonify(batches=batches.list_batches())

    @app.post("/api/batches")
    def create_batch():
        payload = get_request_json()
        choice = payload.get("amazonCategory")
        category = resolve_category(amazon, get_country(payload.get("country")), choice) if choice is not None else None
        return jsonify(batch=batches.create_batch(payload, amazon_category=category)), 201

    @app.get("/api/batches/<batch_id>")
    def api_batch(batch_id):
        details = batches.get_batch(batch_id) if is_id(batch_id) else None
        return jsonify(details) if details else (jsonify(error="没有找到该选品批次。"), 404)

    @app.patch("/api/batches/<batch_id>")
    def rename_batch(batch_id):
        if not is_id(batch_id):
            return jsonify(error="没有找到该选品批次。"), 404
        payload = get_request_json()
        if payload.keys() - {"name"}:
            raise ValueError("请只提交批次名称。")
        try:
            return jsonify(batch=batches.rename_batch(batch_id, payload.get("name")))
        except LookupError as error:
            return jsonify(error=str(error)), 404

    @app.post("/api/batches/<batch_id>/amazon-category")
    def bind_amazon_category(batch_id):
        choice = get_request_json().get("category")
        with job_lock, database.lease():
            batch = batches.category_bindings(batch_id) if is_id(batch_id) else None
            if batch is None:
                return jsonify(error="没有找到该选品批次。"), 404
            category = resolve_category(amazon, batch[0], choice)
            return jsonify(batch=batches.bind_amazon_category(batch_id, category))

    @app.route("/api/batches/<batch_id>/amazon-categories/<node_id>/filters", methods=["GET", "POST"])
    def api_category_filters(batch_id, node_id):
        if not is_id(batch_id) or not is_node_id(node_id):
            return jsonify(error="请指定有效的批次和前台类目。"), 400
        settings = get_request_json() if request.method == "POST" else None
        try:
            return jsonify(settings=batches.category_filters(batch_id, node_id, settings))
        except LookupError as error:
            return jsonify(error=str(error)), 404

    def coverage_batch_id(country):
        batch_id = request.args.get("batchId") or None
        if batch_id is None:
            return None
        if not is_id(batch_id):
            raise ValueError("无效的选品批次 ID。")
        batch = batches.category_bindings(batch_id)
        if batch is None:
            raise TaxonomyError("没有找到该选品批次。", 404)
        if batch[0] != country:
            raise ValueError("类目进度的站点必须与选品批次一致。")
        return batch_id

    @app.get("/api/amazon/categories")
    def amazon_categories():
        country = get_country(request.args.get("country"))
        parent = request.args.get("parent") or None
        if parent is not None and not is_node_id(parent):
            raise ValueError("无效的亚马逊前台类目 ID。")
        tree = amazon.children(country, parent)
        nodes = tree["nodes"]
        with database.lease():
            coverage = batches.amazon_coverage(country, [node["id"] for node in nodes], batch_id=coverage_batch_id(country))
        return jsonify(**{**tree, "nodes": [{**node, "coverage": coverage[node["id"]]["coverage"]} for node in nodes]})

    @app.get("/api/amazon/coverage")
    def amazon_coverage():
        country = get_country(request.args.get("country"))
        node_id = request.args.get("nodeId")
        if not is_node_id(node_id):
            raise ValueError("无效的亚马逊前台类目 ID。")
        with database.lease():
            return jsonify(batches.amazon_coverage(country, [node_id], batch_id=coverage_batch_id(country))[node_id])

    @app.post("/api/amazon/taxonomy/import")
    def import_amazon_tree():
        country = get_country(request.form.get("country"))
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename:
            raise ValueError("请选择亚马逊官方 Browse Tree XML 文件。")
        contents = uploaded.stream.read(MAX_XML_BYTES + 1)
        if len(contents) > MAX_XML_BYTES:
            return jsonify(error="类目文件超过 32 MB，请按亚马逊大类分别导出。"), 413
        return jsonify(amazon.import_xml(country, contents))

    @app.post("/api/batches/<batch_id>/categories")
    def browse_categories(batch_id):
        query = get_request_json().get("query")
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 120:
            return jsonify(error="请输入 1 至 120 个字符的类目关键词。"), 400
        if not mcp.configured:
            return jsonify(error="西柚 MCP 未配置。"), 503
        details = batches.get_batch(batch_id) if is_id(batch_id) else None
        if not details:
            return jsonify(error="没有找到该选品批次。"), 404
        try:
            return jsonify(mcp.categories(details["batch"]["country"], query.strip()))
        except DiscoveryError as error:
            return jsonify(error=str(error)), upstream_error_status(error)

    @app.post("/api/batches/<batch_id>/selections")
    def select_products(batch_id):
        payload = get_request_json()
        if not is_id(batch_id) or not is_id(payload.get("runId")):
            return jsonify(error="请指定有效的批次和筛选运行。"), 400
        try:
            return jsonify(batches.add_selections(batch_id, payload["runId"], payload.get("asins")))
        except LookupError as error:
            return jsonify(error=str(error)), 404

    @app.get("/api/batches/<batch_id>/hits")
    def api_batch_hits(batch_id):
        if not is_id(batch_id):
            return jsonify(error="没有找到该选品批次。"), 404
        query = request.args.get("query", "").strip()
        category_id = request.args.get("categoryId") or None
        if len(query) > 160 or (category_id not in (None, "unscoped") and not is_node_id(category_id)):
            return jsonify(error="命中商品搜索条件无效。"), 400
        page = max(1, min(1000000, request.args.get("page", default=1, type=int)))
        page_size = max(1, min(100, request.args.get("pageSize", default=30, type=int)))
        result = batches.list_hits(batch_id, page, page_size, query, category_id)
        return jsonify(result) if result is not None else (jsonify(error="没有找到该选品批次。"), 404)

    @app.get("/api/batches/<batch_id>/hits/<asin>/runs")
    def api_batch_hit_runs(batch_id, asin):
        if not is_id(batch_id) or not re.fullmatch(r"[A-Z0-9]{10}", asin):
            return jsonify(error="请指定有效的批次和 ASIN。"), 400
        page = max(1, min(1000000, request.args.get("page", default=1, type=int)))
        page_size = max(1, min(100, request.args.get("pageSize", default=12, type=int)))
        return jsonify(batches.list_hit_runs(batch_id, asin, page, page_size))

    def required_result_batch(batch_id):
        if not is_id(batch_id):
            raise ValueError("请先选择一个选品批次。")
        return batch_id

    def result_filter_values(query, duplicates, raw_filters):
        if not isinstance(query, str) or type(duplicates) is not bool or len(query.strip()) > 160:
            raise ValueError("结果集搜索条件无效。")
        return query.strip(), duplicates, parse_selection_filters(raw_filters)

    def selected_result_filters():
        batch_id = required_result_batch(request.args.get("batchId"))
        query, duplicates, filters = result_filter_values(
            request.args.get("query", ""), request.args.get("duplicates") == "1", request.args.get("filters"))
        return query, batch_id, duplicates, filters

    @app.get("/api/selections")
    def api_selections():
        query, batch_id, duplicates, filters = selected_result_filters()
        page = max(1, min(1000000, request.args.get("page", default=1, type=int)))
        page_size = max(1, min(100, request.args.get("pageSize", default=30, type=int)))
        with database.lease():
            result = batches.list_selections(query, page, page_size, batch_id, duplicates, filters=filters)
            result["trafficJob"] = result_traffic_job(result_traffic.latest(batch_id))
            result["sellerLookupConfigured"] = seller_provider.configured
        return jsonify(result)

    @app.get("/api/selections/export.csv")
    def export_selections():
        query, batch_id, duplicates, filters = selected_result_filters()
        if not (query or duplicates or filters):
            raise ValueError("请添加条件并筛选后再导出。")
        with closing(batches.export_selections(query, batch_id, duplicates, filters=filters)) as rows:
            output, size = make_selection_csv(rows)
        return selection_download(output, size, "text/csv", "csv")

    @app.get("/api/selections/export.xlsx")
    def export_selections_xlsx():
        query, batch_id, duplicates, filters = selected_result_filters()
        with closing(batches.export_selections(query, batch_id, duplicates, filters=filters)) as rows:
            results = list(rows)
        output, size = make_selection_xlsx(results)
        return selection_download(output, size, EXCEL_MIME, "xlsx")

    def selection_download(output, size, mime, extension):
        try:
            response = send_file(output, mimetype=mime, as_attachment=True, conditional=False,
                                 download_name=f"西柚选品结果集-{datetime.now():%Y%m%d}.{extension}")
        except BaseException:
            output.close()
            raise
        response.content_length = size
        return response

    def result_traffic_job(run):
        if not run:
            return None
        run_id = run["id"]
        active = run["status"] in {"queued", "running"}
        journal = EnrichmentJournal(database, run_id)
        status = "completed" if run["status"] == "succeeded" else run["status"]
        payload = run["request"] or {}
        scope = {key: payload[key] for key in ("scope", "matchedCount", "skippedCount") if key in payload}
        activity = enrichment_activity(run_id) if active else {}
        if status == "queued":
            activity.update(result_queue_progress(run_id))
        return {**result_job_progress(run), **journal.progress(),
                **scope, "id": run_id, "batchId": payload.get("batchId"),
                "status": status, "processed": run["completed"], "total": run["items"],
                "credits": run["credits"], "error": run["error"], **activity}

    def result_queue_progress(run_id):
        with job_lock:
            ordered = list(pending_jobs)
        if run_id not in ordered:
            return {}
        ahead = ordered.index(run_id)
        progress = {"queueAhead": ahead}
        if not ahead:
            return progress
        with database.session() as cursor:
            cursor.execute("""
                SELECT kind, items, completed,
                       JSON_UNQUOTE(JSON_EXTRACT(response_json, '$.stage')) AS stage,
                       JSON_EXTRACT(response_json, '$.stageProgress') AS stage_progress
                FROM workbench_runs WHERE id = %s AND status IN ('queued', 'running')
            """, (ordered[0],))
            row = cursor.fetchone()
        if row:
            stage = json.loads(row["stage_progress"] or "null") or {}
            progress["blockingTask"] = {"kind": row["kind"], "processed": row["completed"], "total": row["items"],
                                        "stage": row["stage"], "stageProcessed": stage.get("processed"),
                                        "stageTotal": stage.get("total")}
        return progress

    def execute_result_traffic(run_id, stop_event):
        try:
            with database.lease(), observe_mcp_wait(run_id):
                journal = EnrichmentJournal(database, run_id)
                api = TrackedClient(client, database, run_id, stop_event=stop_event, journal=journal,
                                    on_rate_wait=lambda wait: set_job_wait(run_id, wait))
                result_traffic.execute(database.get_run(run_id), api, mcp, journal, stop_event)
        except EnrichmentCancelled:
            result_traffic.finish_cancelled(run_id)
        except Exception as error:
            app.logger.error("Result set traffic job %s failed (%s)", run_id, type(error).__name__)
            try:
                message = (describe_error(error) if isinstance(error, pymysql.MySQLError)
                           else "结果集补查运行失败，已保存此前取得的数据。")
                database.update_run(run_id, status="failed", error=message)
            except pymysql.MySQLError:
                app.logger.error("Could not save failed result set traffic job %s", run_id)
        finally:
            release_screen_job(run_id)

    def submit_result_traffic(run_id):
        stop_event = threading.Event()
        pending_jobs[run_id] = None
        future = executor.submit(execute_result_traffic, run_id, stop_event)
        enrichment_jobs[run_id] = stop_event, future

    @app.post("/api/selections/traffic-details")
    def start_result_traffic():
        body = get_request_json()
        batch_id = required_result_batch(body.get("batchId"))
        scope = body.get("scope")
        if scope not in (None, "filtered"):
            raise ValueError("请选择有效的补查范围。")
        filtered = None
        if scope == "filtered":
            raw_filters = body.get("filters", [])
            if not isinstance(raw_filters, list) or "items" in body:
                raise ValueError("筛选结果补查条件无效。")
            filtered = result_filter_values(body.get("query", ""), body.get("duplicates", False),
                                            json.dumps(raw_filters, ensure_ascii=False))
            if not any(filtered):
                raise ValueError("请添加条件并筛选后再补查。")
        try:
            with job_lock, database.lease():
                run_id, summary = result_traffic.create(
                    batch_id, body.get("items"), body.get("options"), rest_available=bool(client.api_key),
                    mcp_available=mcp.configured, ready=len(pending_jobs) < MAX_WAITING_JOBS, filtered=filtered)
                if run_id is None:
                    return jsonify(id=None, batchId=batch_id, status="completed", processed=0, total=0, credits=0,
                                   knownCredits=0, cached=summary.get("matchedCount", 1) > 0, **summary)
                run = database.get_run(run_id)
                submit_result_traffic(run_id)
            return jsonify(result_traffic_job(run)), 202
        except EnrichmentConflict as error:
            return jsonify(error=str(error)), 409
        except EnrichmentUnavailable as error:
            return jsonify(error=str(error)), 503
        except LookupError as error:
            return jsonify(error=str(error)), 404

    @app.post("/api/selections/seller-details")
    def save_result_seller():
        body = get_request_json()
        batch_id = required_result_batch(body.get("batchId"))
        try:
            return jsonify(seller=result_traffic.save_seller(batch_id, body))
        except LookupError as error:
            return jsonify(error=str(error)), 404

    @app.post("/api/selections/seller-details/lookup")
    def lookup_result_sellers():
        body = get_request_json()
        batch_id = required_result_batch(body.get("batchId"))
        if not seller_provider.configured:
            return jsonify(error="自动查卖家需要配置卖家精灵 MCP 密钥。"), 503
        if not seller_lookup_lock.acquire(blocking=False):
            return jsonify(error="已有卖家精灵查询正在运行，请等待该次查询完成。"), 409
        try:
            return jsonify(result_traffic.lookup_sellers(batch_id, body.get("items"), seller_provider))
        except LookupError as error:
            return jsonify(error=str(error)), 404
        except SellerSpriteError as error:
            return jsonify(error=str(error), chargedUnits=error.charged_units), 502
        finally:
            seller_lookup_lock.release()

    def get_result_traffic_run(run_id):
        run = database.get_run(run_id) if is_id(run_id) else None
        return run if run and run["kind"] == RESULT_TRAFFIC_KIND else None

    @app.get("/api/selections/traffic-details/<run_id>")
    def get_result_traffic(run_id):
        with database.lease():
            run = get_result_traffic_run(run_id)
            if not run:
                return jsonify(error="没有找到该结果集补查任务。"), 404
            return jsonify(result_traffic_job(run))

    @app.post("/api/selections/traffic-details/<run_id>/stop")
    def stop_result_traffic(run_id):
        with job_lock, database.lease():
            run = get_result_traffic_run(run_id)
            if not run:
                return jsonify(error="没有找到该结果集补查任务。"), 404
            if run["status"] in {"queued", "running"}:
                job = enrichment_jobs.get(run_id)
                if job is None:
                    return jsonify(error="结果集补查当前不在后台运行。"), 409
                stop_event, future = job
                EnrichmentJournal(database, run_id).request_cancel()
                stop_event.set()
                if future.cancel():
                    result_traffic.finish_cancelled(run_id)
                    pending_jobs.pop(run_id, None)
                    enrichment_jobs.pop(run_id)
                else:
                    return jsonify(id=run_id, status=run["status"], cancelRequested=True), 202
        return jsonify(result_traffic_job(database.get_run(run_id)))

    def screen_job_failed(run_id, error):
        app.logger.error("Screening job %s failed (%s)", run_id, type(error).__name__)
        try:
            saved = database.get_run(run_id)
            resumable = (saved and isinstance(saved["data"], dict) and
                         saved["data"].get("resumeStage") == "amazonScope")
            reason = (describe_error(error) if isinstance(error, pymysql.MySQLError)
                      else "选品任务运行失败，请查看请求并重试。")
            database.update_run(run_id, status="interrupted" if resumable else "failed", error=reason)
        except pymysql.MySQLError:
            app.logger.error("Could not save failed screening job %s", run_id)

    def execute_screen(run_id, batch_id, payload):
        try:
            with database.lease(), observe_mcp_wait(run_id):
                database.update_run(run_id, status="running", credits=0)
                usage = TrackedClient(client, database, run_id)
                source = None
                discovered = None
                source_notices = []
                source_partial = False
                amazon_category = payload.get("amazonCategory")
                preliminary = payload.get("screenMode") == "preliminary"
                discovery_only = payload.get("discoveryOnly") is True

                if options := payload.get("discovery"):
                    source = {**options, "fetched": 0}

                    def report_page(counters):
                        source.update(counters)
                        database.update_run(run_id, credits=source.get("credits"),
                                            response_json={"stage": "正在查找类目候选", "discovery": source})

                    report_page({"credits": 0})
                    try:
                        if discovery_only:
                            found = mcp.find_direct_products(payload["country"], amazon_category,
                                payload["filters"], options["maxCandidates"], progress=report_page)
                        elif options.get("mode") == "automatic":
                            found = mcp.find_amazon_products(payload["country"], amazon_category,
                                payload["filters"], options["maxCandidates"], progress=report_page)
                        else:
                            found = mcp.find_products(payload["country"], options["categoryId"],
                                payload["filters"], options["maxCandidates"], progress=report_page)
                    except DiscoveryError as error:
                        database.update_run(run_id, status="failed", error=limit_text(str(error), 1200),
                                            credits=error.credits)
                        return
                    discovered = {row["asin"]: row for row in found["rows"]}
                    source.update({"total": found["total"], "fetched": len(discovered),
                                   "truncated": bool(found.get("truncated")), "credits": found.get("credits")})
                    if found.get("candidateSources") is not None:
                        source["candidateSources"] = found["candidateSources"]
                    source_notices = list(found.get("notices") or [])
                    source_partial = bool(found.get("partial"))
                    source["partial"] = source_partial
                    usage.record_credits(source["credits"], uncertain=source["credits"] is None)
                    payload = {**payload, "asins": list(discovered)}
                    batches.record_discovery(batch_id, run_id, payload, source)

                def report(completed, matched, data=None):
                    changes = {"completed": completed, "matched": matched}
                    if data is not None:
                        changes["response_json"] = {**data, "discovery": source} if source is not None else data
                    database.update_run(run_id, **changes)

                def save_scope(checkpoint, row_index=None):
                    if row_index is None and source is not None:
                        checkpoint = {**checkpoint, "discovery": source, "notices": source_notices}
                    batches.checkpoint_amazon_scope(run_id, checkpoint, row_index, credits=usage.credit_total)

                scope = None if discovery_only else amazon_category
                result = screen_candidates(usage, payload, report, discovered=discovered, amazon_category=scope,
                    verify_category=category_verifier(usage, persist=not preliminary) if scope is not None else None,
                    preliminary=preliminary, scope_progress=save_scope if preliminary and scope is not None else None)
                if source is not None:
                    result["discovery"] = source
                    result["notices"] = source_notices + (result.get("notices") or [])
                summary = result["summary"]
                state = "partial" if source_partial or summary.get("stopped") else "succeeded"
                notices = result.get("notices") or []
                error = limit_text(notices[0], 1200) if notices and state == "partial" else None
                batches.finish_screen_run(run_id, state, result, error, credits=usage.credit_total)
        except Exception as exc:
            screen_job_failed(run_id, exc)
        finally:
            release_screen_job(run_id)

    def execute_screen_resume(run_id, work):
        try:
            with database.lease(), observe_mcp_wait(run_id):
                database.update_run(run_id, status="running")
                usage = TrackedClient(client, database, run_id, credits=work["credits"])

                def save_scope(checkpoint, row_index=None):
                    batches.checkpoint_amazon_scope(run_id, checkpoint, row_index, credits=usage.credit_total)

                result = resume_amazon_scope(work["request"], work["data"],
                    category_verifier(usage, persist=False), save_scope)
                partial = result["summary"]["stopped"] or result.get("discovery", {}).get("partial")
                notices = result.get("notices") or []
                error = limit_text(notices[0], 1200) if notices and partial else None
                batches.finish_screen_run(run_id, "partial" if partial else "succeeded", result,
                                          error, credits=usage.credit_total)
        except Exception as error:
            screen_job_failed(run_id, error)
        finally:
            release_screen_job(run_id)

    @app.post("/api/runs/<run_id>/resume")
    def start_screen_resume(run_id):
        if not is_id(run_id):
            return jsonify(error="请指定有效的初筛运行。"), 400
        expected = get_request_json().get("expectedItems")
        if type(expected) is not int or expected < 0:
            return jsonify(error="请先刷新运行记录，确认待核验商品的数量。"), 400
        if not mcp.configured:
            return jsonify(error="西柚 MCP 未配置。"), 503
        try:
            with job_lock, database.lease():
                if run_id in pending_jobs:
                    return jsonify(error="这次核验已在队列或运行中。"), 409
                if len(pending_jobs) >= MAX_WAITING_JOBS:
                    return jsonify(error="任务队列已满，请等待已有任务完成。"), 409
                work = batches.queue_screen_resume(run_id, expected)
                pending_jobs[run_id] = None
                executor.submit(execute_screen_resume, run_id, work)
        except ScreenResumeConflict as error:
            return jsonify(error=str(error)), 409
        except LookupError as error:
            return jsonify(error=str(error)), 404
        return jsonify(runId=run_id), 202

    @app.post("/api/screen")
    def start_screen():
        body = get_request_json()
        batch_id = body.get("batchId")
        if is_selector() and batch_id is None:
            return jsonify(error="请从选品批次发起筛选。"), 400
        if batch_id is not None and not is_id(batch_id):
            return jsonify(error="请指定有效的选品批次。"), 400
        node_id = body.get("amazonCategoryId")
        if node_id is not None and (not batch_id or not is_node_id(node_id)):
            return jsonify(error="请在当前批次选择有效的亚马逊前台类目。"), 400
        automatic = body.get("autoDiscover") is True
        if automatic:
            if not batch_id or not node_id:
                return jsonify(error="请先选择当前批次要筛选的亚马逊前台类目。"), 400
            if body.get("discovery") is not None:
                return jsonify(error="自动筛选使用已选类目和筛选条件。"), 400
            candidate_limit = body.get("maxCandidates", DEFAULT_CANDIDATE_LIMIT)
            if type(candidate_limit) is not int or candidate_limit not in DISCOVERY_LIMITS:
                return jsonify(error="请选择本轮筛选的候选上限。"), 400
        options = None if automatic else validate_discovery_options(body.get("discovery"))
        finding = automatic or options is not None
        if finding and not batch_id:
            return jsonify(error="类目找品需要在一个批次内运行。"), 400
        if finding and body.get("asins") not in (None, []):
            return jsonify(error="类目找品请在类目入口提交。"), 400
        payload = validate_screen_request(body, allow_empty_asins=finding)
        if payload["details"]["trafficSources"]:
            raise ValueError("选品筛选仅支持两期流量汇总。")
        screen_mode = body.get("screenMode")
        discovery_only = body.get("discoveryOnly", False)
        if type(discovery_only) is not bool or (discovery_only and screen_mode != "preliminary"):
            return jsonify(error="无法识别西柚初筛方式。"), 400
        if screen_mode is not None and screen_mode != "preliminary":
            return jsonify(error="无法识别筛选方式。"), 400
        filters = payload["filters"]
        if screen_mode == "preliminary":
            if not automatic or filters["marketOrganicRatioMin"] is None:
                return jsonify(error="请选定批次类目，并填写近 30 天自然流量得分占比。"), 400
            weekly = ("organicMin", "organicMax", "priorOrganicMin", "priorOrganicMax", "organicRatioMin")
            if any(filters[key] is not None for key in weekly):
                return jsonify(error="请在初筛完成后为通过的商品补查两期流量和来源得分。"), 400
            payload["screenMode"] = screen_mode
            if discovery_only:
                deferred = ("salesMin", "salesMax", "bsrMin", "bsrMax")
                if any(filters[key] is not None for key in deferred):
                    return jsonify(error="近 30 天订单量和大类 BSR 请在初筛后按需补查。"), 400
                payload["discoveryOnly"] = True
        elif filters["marketOrganicRatioMin"] is not None:
            return jsonify(error="近 30 天自然流量得分占比仅适用于类目初筛。"), 400
        if finding and not mcp.configured:
            return jsonify(error="西柚 MCP 未配置。"), 503
        if options is not None:
            payload["discovery"] = options
        if not discovery_only and not client.api_key:
            return jsonify(error="服务端缺少西柚 API Key。"), 503
        country, total = payload["country"], len(payload["asins"])
        with job_lock, database.lease():
            if len(pending_jobs) >= MAX_WAITING_JOBS:
                return jsonify(error="任务队列已满，请等待已有任务完成。"), 409
            if batch_id:
                selected = batches.category_bindings(batch_id)
                if selected is None:
                    return jsonify(error="没有找到该选品批次。"), 404
                batch_country, categories = selected
                if batch_country != country:
                    return jsonify(error="筛选站点必须与选品批次的站点一致。"), 400
                if node_id is not None:
                    category = next((item for item in categories if item["id"] == node_id), None)
                    if category is None:
                        return jsonify(error="该类目尚未添加到当前批次。"), 400
                elif len(categories) > 1:
                    return jsonify(error="请选择本次要筛选的前台类目。"), 400
                else:
                    category = categories[0] if categories else None
                if category is not None:
                    if not mcp.configured:
                        return jsonify(error="核验亚马逊前台类目需要配置西柚 MCP。"), 503
                    payload["amazonCategory"] = category
                    if automatic:
                        options = {"mode": "automatic", "categoryName": category["name"],
                                   "maxCandidates": candidate_limit}
                        payload["discovery"] = options
            scope_name = (payload.get("amazonCategory") or {}).get("name")
            title_detail = scope_name or (options["categoryName"] if options else f"{total} 个 ASIN")
            label = "类目初筛" if screen_mode == "preliminary" else "类目找品" if options else "选品筛选"
            title = limit_text(f"{country} {label} · {title_detail}", 160)
            try:
                run_id = (batches.new_run(batch_id, title, payload, total) if batch_id else
                          database.new_run("screen", title, payload, total))
            except LookupError as error:
                return jsonify(error=str(error)), 404
            pending_jobs[run_id] = None
            executor.submit(execute_screen, run_id, batch_id, payload)
        return jsonify(runId=run_id), 202

    return app


class TrackedClient:
    def __init__(self, client, database, run_id, *, credits=0, on_rate_wait=None, stop_event=None, journal=None):
        self.client = client
        self.database = database
        self.run_id = run_id
        self.credits = credits if credits is not None else 0
        self.missing_billing = credits is None
        self.on_rate_wait = on_rate_wait
        self.stop_event = stop_event
        self.journal = journal
        self.received_at = None

    @property
    def credit_total(self):
        return None if self.missing_billing else self.credits

    @property
    def cancel_requested(self):
        return self.stop_event is not None and self.stop_event.is_set()

    def call(self, endpoint_id, payload):
        if self.journal is None:
            result = self.client.call(endpoint_id, payload)
            self.record_credits(result.get("credits"), result.get("traceId"),
                                uncertain=result.get("ok") or result.get("status", 0) >= 500)
            return result
        check_enrichment_cancelled(self.stop_event)
        self.received_at = None
        key = self.journal.key(endpoint_id, payload)
        state, saved = self.journal.read(key)
        if state == "saved":
            self.received_at = saved.get("_receivedAt")
            return saved
        if state == "unconfirmed":
            return {"ok": False, "status": 409, "data": {"reason": "EnrichmentUnconfirmed"}}
        first_attempt = 1
        if state == "retry":
            self.wait_for_retry(saved)
            first_attempt = saved["attempt"] + 1

        cancellable_call = getattr(self.client, "call_enrichment", None)

        def before_request():
            check_enrichment_cancelled(self.stop_event)
            self.journal.begin(key)
            check_enrichment_cancelled(self.stop_event)

        for attempt in count(first_attempt):
            check_enrichment_cancelled(self.stop_event)
            if cancellable_call is None:
                before_request()
                result = self.client.call(endpoint_id, payload)
            else:
                result = cancellable_call(endpoint_id, payload, self.stop_event, before_request)
            retry_after = rest_rate_limit_delay(result)
            credits, trace_id = result.get("credits"), result.get("traceId")
            if retry_after is None:
                self.received_at = datetime.now(timezone.utc).isoformat()
                result = {**result, "_receivedAt": self.received_at}
                self.journal.save(key, result, credits, trace_id,
                                  uncertain=credits is None and (result.get("ok") or result.get("status", 0) >= 500))
                return result
            delay = max(min(2 ** min(attempt, 6), REST_MAX_BACKOFF), retry_after)
            wait = rate_wait(delay, attempt, "rest", endpointId=endpoint_id)
            self.journal.defer(key, wait, credits, trace_id)
            self.wait_for_retry(wait)

    def wait_for_retry(self, wait):
        delay = remaining_wait(wait)
        if delay <= 0:
            return
        self.on_rate_wait(wait)
        try:
            while delay > 0:
                self.stop_event.wait(min(delay, 60))
                check_enrichment_cancelled(self.stop_event)
                delay = remaining_wait(wait)
        finally:
            self.on_rate_wait(None)

    def record_credits(self, credits, trace_id=None, *, uncertain=False, persist=True):
        if credits is not None:
            self.credits += credits
        elif uncertain:
            self.missing_billing = True
        if not persist:
            return
        changes = {"credits": self.credit_total}
        if trace_id:
            changes["trace_id"] = limit_text(trace_id, 160)
        self.database.update_run(self.run_id, **changes)


def get_request_json():
    value = request.get_json(silent=True)
    if not isinstance(value, dict):
        raise ValueError("请提交 JSON 对象。")
    return value


def is_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def is_node_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9]{1,24}", value) is not None


def get_country(value):
    country = value.strip().upper() if isinstance(value, str) else ""
    if country not in COUNTRIES:
        raise ValueError("请选择有效的亚马逊站点。")
    return country


def resolve_category(taxonomy, country, choice):
    path = choice.get("path") if isinstance(choice, dict) else None
    if not isinstance(path, list) or not 1 <= len(path) <= 24:
        raise ValueError("请选择一个带有完整路径的亚马逊前台类目。")
    ids = [node.get("id") if isinstance(node, dict) else None for node in path]
    if not all(is_node_id(node_id) for node_id in ids) or ids[-1] != choice.get("id"):
        raise ValueError("亚马逊前台类目路径无效，请重新选择。")
    return taxonomy.resolve(country, ids)


def validate_discovery_options(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("类目找品参数无效。")
    category_id = value.get("categoryId")
    label = value.get("categoryName")
    limit = value.get("maxCandidates")
    if not isinstance(category_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", category_id):
        raise ValueError("请先选择一个亚马逊类目。")
    if not isinstance(label, str) or not label.strip():
        raise ValueError("类目名称无效，请重新选择。")
    if type(limit) is not int or limit not in DISCOVERY_LIMITS:
        raise ValueError("请选择本轮查品的候选上限。")
    return {"categoryId": category_id, "categoryName": label.strip()[:220], "maxCandidates": limit}


def upstream_error_status(error):
    status = error.status
    return status if isinstance(status, int) and 400 <= status <= 599 else 502


def get_safe_payload(payload, api_key):
    try:
        serialized = json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("接口参数包含无效的 JSON 值。") from None
    if api_key in serialized:
        raise ValueError("请求体里包含服务端凭据，请移除后再发送。")


def limit_text(value, max_length):
    return str(value)[:max_length] if value is not None else None


def recover_on_start(application):
    recover = application.extensions["recover_enrichment"]
    try:
        recover()
    except pymysql.MySQLError:
        def wait_for_database():
            while True:
                sleep(5)
                try:
                    recover()
                    return
                except pymysql.MySQLError:
                    continue

        threading.Thread(target=wait_for_database, name="enrichment-recovery", daemon=True).start()


if __name__ == "__main__":
    from werkzeug.serving import make_server

    application = create_app()
    port = application.config["WORKBENCH_PORT"]
    server = make_server("127.0.0.1", port, application, threaded=True)
    recover_on_start(application)
    print(f"Xiyou Workbench: http://127.0.0.1:{port}", flush=True)
    server.serve_forever()
