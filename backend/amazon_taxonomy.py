import argparse
import io
import json
import logging
import re
import threading
from collections import defaultdict, deque
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4
from xml.etree import ElementTree

from .amazon_category_snapshot import SNAPSHOT_MARKETS, snapshot_edges, snapshot_url
from .config import ROOT, local_values, workbench_state_dir


MAX_XML_BYTES = 32 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 24 * 1024 * 1024
NODE_ID = re.compile(r"[0-9]{1,32}\Z")
REPORT_URL = "https://developer-docs.amazon/sp-api/docs/report-type-values-browse-tree"
US_HOME_SOURCE = "https://www.amazon.com/Best-Sellers-Home-Kitchen/zgbs/home-garden"
MARKET_DOMAINS = {
    "US": "com", "CA": "ca", "MX": "com.mx", "BR": "com.br", "UK": "co.uk",
    "DE": "de", "ES": "es", "IT": "it", "FR": "fr", "JP": "co.jp",
    "AU": "com.au", "SA": "sa", "AE": "ae",
}


class TaxonomyError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _is_node_id(value):
    return isinstance(value, str) and NODE_ID.fullmatch(value) is not None


def _node_url(country, node_id):
    return f"https://www.amazon.{MARKET_DOMAINS[country]}/b?node={node_id}"


def _local_name(name):
    return name.rsplit("}", 1)[-1]


def _report_nodes(raw_xml):
    if not isinstance(raw_xml, bytes) or not raw_xml:
        raise TaxonomyError("请选择有效的亚马逊 Browse Tree Report XML 文件。")
    if len(raw_xml) > MAX_XML_BYTES:
        raise TaxonomyError("Browse Tree Report XML 最多可导入 32 MiB。", 413)
    if re.search(br"<\s*!\s*(?:DOCTYPE|ENTITY)\b", raw_xml.replace(b"\x00", b""), re.IGNORECASE):
        raise TaxonomyError("Browse Tree Report XML 不应包含 DTD 或实体声明。")

    nodes = {}
    edges = set()
    roots = set()
    explicit_roots = set()
    try:
        elements = iter(ElementTree.iterparse(io.BytesIO(raw_xml), events=("start", "end")))
        _, root = next(elements)
        if _local_name(root.tag) != "Result":
            raise TaxonomyError("XML 根元素应为 Amazon Browse Tree Report 的 Result。")
        for event, element in elements:
            if event != "end" or _local_name(element.tag) != "Node":
                continue
            values = {_local_name(child.tag): child for child in element}

            def field(name):
                item = values.get(name)
                return "" if item is None else (item.text or "").strip()

            node_id = field("browseNodeId")
            name = " ".join((field("browseNodeName") or field("browseNodeStoreContextName")).split())
            if not _is_node_id(node_id) or not 1 <= len(name) <= 400:
                raise TaxonomyError("Browse Tree Report 含有无效类目 ID 或名称。")
            child_flag = field("hasChildren").lower()
            if child_flag not in {"", "false", "true", "0", "1"}:
                raise TaxonomyError("Browse Tree Report 的 hasChildren 格式有误。")
            has_children = None if not child_flag else child_flag in {"true", "1"}
            nodes[node_id] = {"name": name, "hasChildren": has_children}

            raw_path = field("browsePathById")
            if raw_path:
                path = [piece.strip() for piece in raw_path.split(",")]
                if path[-1] != node_id:
                    path.append(node_id)
                if len(path) > 64 or not all(_is_node_id(part) for part in path) or len(set(path)) != len(path):
                    raise TaxonomyError("Browse Tree Report 含有无效的类目路径。")
                roots.add(path[0])
                edges.update(zip(path, path[1:]))
            else:
                explicit_roots.add(node_id)

            children = values.get("childNodes")
            if children is not None:
                for child in children:
                    if _local_name(child.tag) != "id":
                        continue
                    child_id = (child.text or "").strip()
                    if not _is_node_id(child_id) or child_id == node_id:
                        raise TaxonomyError("Browse Tree Report 含有无效的子类目。")
                    edges.add((node_id, child_id))
            try:
                root.remove(element)
            except ValueError as error:
                raise TaxonomyError("Browse Tree Report 的 Node 必须位于 Result 内。") from error
    except (ElementTree.ParseError, StopIteration, LookupError) as error:
        raise TaxonomyError("无法读取 Amazon Browse Tree Report XML。") from error

    if not nodes:
        raise TaxonomyError("Browse Tree Report XML 中没有类目。")
    child_ids = {child for _, child in edges}
    roots.update(explicit_roots - child_ids)
    return nodes, edges, roots


class AmazonTaxonomy:
    """Offline index of Amazon storefront nodes and imported reports."""

    def __init__(self, cache_dir=None):
        self._cache_dir = Path(cache_dir) if cache_dir is not None else ROOT / ".local" / "amazon-taxonomy"
        self._seed = _load_seed()
        self._trees = {}
        self._lock = threading.RLock()

    @staticmethod
    def _validate_country(country):
        if not isinstance(country, str) or country not in MARKET_DOMAINS:
            raise TaxonomyError("请选择应用支持的亚马逊站点。")

    def _file(self, country):
        return self._cache_dir / f"{country}.json"

    def _storefront(self, country, roots, verified):
        snapshot = self._cache_dir / f"{country}.storefront.json"
        if country not in SNAPSHOT_MARKETS or not snapshot.is_file():
            return {}
        try:
            with snapshot.open("rb") as report:
                return _storefront_edges(report.read(MAX_SNAPSHOT_BYTES + 1), country, roots, verified)
        except (OSError, ValueError) as error:
            logging.getLogger(__name__).warning("Could not load %s storefront categories: %s", country, error)
            return {}

    def _base_tree(self, country):
        roots = set()
        nodes = {}
        edges = set()
        market_roots = self._seed["markets"].get(country, [])
        for node_id, name in market_roots:
            nodes[node_id] = {"name": name, "hasChildren": None}
            roots.add(node_id)
        verified = _verified_edges(country)
        storefront = self._storefront(country, market_roots, verified)
        edge_names = {parent: dict(children) for parent, children in storefront.items()}
        for parent, children in verified.items():
            edge_names.setdefault(parent, {}).update(children)
        for parent, children in edge_names.items():
            for node_id, name in children.items():
                nodes.setdefault(node_id, {"name": name, "hasChildren": None})
                edges.add((parent, node_id))
        return {"nodes": nodes, "edges": edges, "roots": roots, "edge_names": edge_names,
                "storefront_parents": storefront.keys(), "verified_parents": verified.keys()}

    @classmethod
    def _combine(cls, base, report):
        if report is None:
            tree = {**base}
        else:
            tree = {**base, "nodes": {**base["nodes"], **report["nodes"]},
                    "edges": base["edges"] | report["edges"], "roots": base["roots"] | report["roots"]}
        tree.update(base=base, report=report)
        cls._index(tree)
        return tree

    def _tree(self, country):
        if country in self._trees:
            return self._trees[country]
        base = self._base_tree(country)
        file = self._file(country)
        report = None
        if file.is_file():
            try:
                cache = json.loads(file.read_text(encoding="utf-8"))
                report = {"nodes": cache["nodes"], "edges": {tuple(edge) for edge in cache["edges"]},
                          "roots": set(cache["roots"])}
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise TaxonomyError("本地 Amazon 类目索引无法读取，请重新检查已导入的文件。", 500) from error
        tree = self._combine(base, report)
        self._trees[country] = tree
        return tree

    @staticmethod
    def _index(tree):
        by_parent = defaultdict(set)
        missing = False
        for parent, child in tree["edges"]:
            if parent in tree["nodes"] and child in tree["nodes"]:
                by_parent[parent].add(child)
            else:
                missing = True
        tree["by_parent"] = by_parent
        tree["linked_roots"] = (tree["roots"] & tree["nodes"].keys()) - {
            child for children in by_parent.values() for child in children
        }
        tree["partial"] = missing or any(node["hasChildren"] is not False and not by_parent.get(node_id)
                                         for node_id, node in tree["nodes"].items())

    @staticmethod
    def _reachable(tree):
        seen = set(tree["linked_roots"])
        pending = deque(seen)
        while pending:
            parent = pending.popleft()
            new = tree["by_parent"].get(parent, set()) - seen
            seen.update(new)
            pending.extend(new)
        return seen

    @staticmethod
    def _name(tree, node_id, parent=None):
        return tree["edge_names"].get(parent, {}).get(node_id, tree["nodes"][node_id]["name"])

    def children(self, country, parent=None):
        self._validate_country(country)
        if parent not in (None, "") and not _is_node_id(parent):
            raise TaxonomyError("无效的亚马逊类目 ID。")
        with self._lock:
            tree = self._tree(country)
            if not tree["nodes"]:
                return {"nodes": [], "source": None, "partial": True, "parentHasChildren": None,
                        "notice": "本站点需要先导入官方 Amazon Browse Tree Report XML。"}
            if parent in (None, ""):
                ids = tree["linked_roots"]
            elif parent in tree["nodes"]:
                ids = tree["by_parent"].get(parent, ())
            else:
                raise TaxonomyError("亚马逊类目不在本站点已载入的目录中。", 404)
            parent_has_children = True if parent and ids else tree["nodes"].get(parent, {}).get("hasChildren")
            notice = None
            if parent in (None, "") and tree["partial"]:
                notice = ("已加载本站点的公开多级类目。可在「类目进度」导入官方类目报告补充其他分支。"
                          if tree["storefront_parents"] else
                          "部分下级类目可在「类目进度」导入官方 Browse Tree Report XML 补齐。")
            elif parent and not ids and parent_has_children is not False:
                notice = "可在「类目进度」导入包含此分支的官方 Browse Tree Report XML。"
            source = self._seed.get("sources", {}).get(country, self._seed["source"])
            if tree["report"] is not None:
                source = REPORT_URL
            elif parent in tree["storefront_parents"] or (not parent and tree["storefront_parents"]):
                source = f"https://sellermagnet-api.com/amazon-categories/{country.lower()}"
            elif parent in tree["verified_parents"]:
                source = US_HOME_SOURCE if country == "US" and parent in {"1055398", "284507"} else _node_url(country, parent)
            return {
                "nodes": [self._public_node(country, tree, node_id, parent)
                          for node_id in sorted(ids, key=lambda item: self._name(tree, item, parent).casefold())],
                "source": source,
                "partial": tree["partial"],
                "parentHasChildren": parent_has_children,
                "notice": notice,
            }

    def _public_node(self, country, tree, node_id, parent):
        node = tree["nodes"][node_id]
        return {"id": node_id, "name": self._name(tree, node_id, parent), "url": _node_url(country, node_id),
                "hasChildren": True if tree["by_parent"].get(node_id) else node["hasChildren"]}

    def resolve(self, country, path_ids):
        self._validate_country(country)
        if not isinstance(path_ids, list) or not 1 <= len(path_ids) <= 64 or not all(map(_is_node_id, path_ids)):
            raise TaxonomyError("请逐级选择亚马逊前台类目。")
        if len(set(path_ids)) != len(path_ids):
            raise TaxonomyError("亚马逊类目路径不能包含重复节点。")
        with self._lock:
            tree = self._tree(country)
            allowed = tree["linked_roots"]
            result = []
            parent = None
            for node_id in path_ids:
                if node_id not in allowed:
                    raise TaxonomyError("该亚马逊类目路径不在本站点目录，请重新选择。")
                result.append({"id": node_id, "name": self._name(tree, node_id, parent)})
                allowed = tree["by_parent"].get(node_id, ())
                parent = node_id
            node_id = path_ids[-1]
            return {"id": node_id, "name": result[-1]["name"], "path": result, "url": _node_url(country, node_id)}

    def import_xml(self, country, raw_bytes):
        self._validate_country(country)
        nodes, edges, roots = _report_nodes(raw_bytes)
        with self._lock:
            current = self._tree(country)
            previous = current["report"] or {"nodes": {}, "edges": set(), "roots": set()}
            report = {"nodes": {**previous["nodes"], **nodes}, "edges": previous["edges"] | edges,
                      "roots": previous["roots"] | roots}
            tree = self._combine(current["base"], report)
            reachable = self._reachable(tree)
            imported_reachable = len(nodes.keys() & reachable)
            if imported_reachable == 0:
                raise TaxonomyError("该报告缺少可从顶级类目访问的路径，请导入含父级的类目报告。")
            saved = {"nodes": report["nodes"], "edges": sorted(report["edges"]), "roots": sorted(report["roots"])}
            target = self._file(country)
            temporary = target.with_name(f"{target.name}.{uuid4().hex}.tmp")
            try:
                self._cache_dir.mkdir(parents=True, exist_ok=True)
                temporary.write_text(json.dumps(saved, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                temporary.replace(target)
            except OSError as error:
                if temporary.is_file():
                    temporary.unlink(missing_ok=True)
                raise TaxonomyError("项目的本地类目目录无法写入，请检查权限。", 500) from error
            self._trees[country] = tree
            return {"nodesImported": len(nodes), "nodesAvailable": len(reachable),
                    "unlinked": len(nodes) - imported_reachable, "source": REPORT_URL}


def _load_seed():
    seed = json.loads((ROOT / "data" / "amazon_categories.json").read_text(encoding="utf-8"))
    extension = ROOT / "data" / "amazon_extended_roots.json"
    if extension.is_file():
        extra = json.loads(extension.read_text(encoding="utf-8"))
        seed["sources"] = {country: links[0] for country, links in extra.get("sources", {}).items() if links}
        for country, entries in extra["markets"].items():
            roots = dict(entries)
            roots.update(seed["markets"].get(country, []))
            seed["markets"][country] = list(roots.items())
    return seed


def _verified_edges(country):
    edges = {}
    for file in sorted((ROOT / "data").glob(f"amazon_{country.lower()}_*_verified.json")):
        for parent, children in json.loads(file.read_text(encoding="utf-8-sig")).items():
            edges.setdefault(parent, {}).update(children)
    return edges


def _storefront_edges(raw, country, roots, verified):
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise ValueError("Storefront snapshot exceeds the maximum size.")
    children = snapshot_edges(json.loads(raw), roots, country=country, verified_edges=verified)
    if not children:
        raise ValueError(f"{country} storefront snapshot has no matched category branches.")
    return children


def install_storefront(raw, cache_dir, country="US"):
    if country not in SNAPSHOT_MARKETS:
        raise ValueError("No public snapshot is configured for this marketplace.")
    roots = _load_seed()["markets"].get(country, [])
    children = _storefront_edges(raw, country, roots, _verified_edges(country))
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{country}.storefront.json"
    temporary = target.with_name(f"{target.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(raw)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return sum(map(len, children.values()))


def main():
    parser = argparse.ArgumentParser(description="Install a public Amazon storefront category snapshot.")
    parser.add_argument("--country", choices=sorted(SNAPSHOT_MARKETS), default="US", help="Amazon marketplace (default: US).")
    parser.add_argument("--file", type=Path, help="Use a downloaded SellerMagnet JSON file for this marketplace.")
    args = parser.parse_args()
    cache_dir = workbench_state_dir(local_values()) / "amazon-taxonomy"
    try:
        if args.file:
            with args.file.open("rb") as source:
                raw = source.read(MAX_SNAPSHOT_BYTES + 1)
        else:
            with urlopen(snapshot_url(args.country), timeout=30) as source:
                raw = source.read(MAX_SNAPSHOT_BYTES + 1)
        count = install_storefront(raw, cache_dir, args.country)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Could not install {args.country} storefront categories: {error}\n")
    print(f"Installed {count:,} {args.country} category links in {cache_dir}. Restart the workbench to reload.")


if __name__ == "__main__":
    main()
