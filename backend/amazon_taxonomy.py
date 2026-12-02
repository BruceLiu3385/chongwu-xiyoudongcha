import io
import json
import re
import threading
from collections import defaultdict, deque
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree

from .config import ROOT


MAX_XML_BYTES = 32 * 1024 * 1024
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
    """Offline index of Amazon's published roots and optionally imported reports."""

    def __init__(self, cache_dir=None):
        self._cache_dir = Path(cache_dir) if cache_dir is not None else ROOT / ".local" / "amazon-taxonomy"
        self._seed = json.loads((ROOT / "data" / "amazon_categories.json").read_text(encoding="utf-8"))
        snapshot = ROOT / "data" / "amazon_us_home_verified.json"
        self._us_home = json.loads(snapshot.read_text(encoding="utf-8-sig")) if snapshot.is_file() else {}
        self._trees = {}
        self._lock = threading.RLock()

    @staticmethod
    def _validate_country(country):
        if not isinstance(country, str) or country not in MARKET_DOMAINS:
            raise TaxonomyError("请选择应用支持的亚马逊站点。")

    def _file(self, country):
        return self._cache_dir / f"{country}.json"

    def _tree(self, country):
        if country in self._trees:
            return self._trees[country]
        roots = set()
        nodes = {}
        edges = set()
        edge_names = {}
        for node_id, name in self._seed["markets"].get(country, []):
            nodes[node_id] = {"name": name, "hasChildren": None}
            roots.add(node_id)
        if country == "US":
            edge_names = self._us_home
            for parent, children in self._us_home.items():
                for node_id, name in children.items():
                    nodes[node_id] = {"name": name, "hasChildren": None}
                    edges.add((parent, node_id))
        file = self._file(country)
        imported = file.is_file()
        if imported:
            try:
                cache = json.loads(file.read_text(encoding="utf-8"))
                nodes.update(cache["nodes"])
                edges.update(tuple(edge) for edge in cache["edges"])
                roots.update(cache["roots"])
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise TaxonomyError("本地 Amazon 类目索引无法读取，请重新检查已导入的文件。", 500) from error
        tree = {"nodes": nodes, "edges": edges, "roots": roots, "edge_names": edge_names, "imported": imported}
        self._index(tree)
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
                return {"nodes": [], "source": None, "partial": True,
                        "notice": "本站点需要先导入官方 Amazon Browse Tree Report XML。"}
            if parent in (None, ""):
                ids = tree["linked_roots"]
            elif parent in tree["nodes"]:
                ids = tree["by_parent"].get(parent, ())
            else:
                raise TaxonomyError("亚马逊类目不在本站点已载入的目录中。", 404)
            current = tree["nodes"].get(parent, {})
            notice = None
            if not tree["imported"]:
                notice = "当前使用公开类目目录。导入官方 Amazon Browse Tree Report XML 可补齐更细层级。"
            elif parent not in (None, "") and not ids and current.get("hasChildren") is not False:
                notice = "当前目录缺少该类目的子类目，可导入包含该分支的官方 XML。"
            elif parent in (None, "") and tree["partial"]:
                notice = "已载入公开目录与导入的 Amazon 报告。仍可导入其他分支以补齐类目。"
            source = self._seed["source"]
            if tree["imported"]:
                source = REPORT_URL
            elif country == "US" and parent in self._us_home:
                source = US_HOME_SOURCE
            return {
                "nodes": [self._public_node(country, tree, node_id, parent)
                          for node_id in sorted(ids, key=lambda item: self._name(tree, item, parent).casefold())],
                "source": source,
                "partial": tree["partial"],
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
            tree = {"nodes": {**current["nodes"], **nodes}, "edges": current["edges"] | edges,
                    "roots": current["roots"] | roots, "edge_names": current["edge_names"], "imported": True}
            self._index(tree)
            reachable = self._reachable(tree)
            imported_reachable = len(nodes.keys() & reachable)
            if imported_reachable == 0:
                raise TaxonomyError("该报告缺少可从顶级类目访问的路径，请导入含父级的类目报告。")
            saved = {"nodes": tree["nodes"], "edges": sorted(tree["edges"]), "roots": sorted(tree["roots"])}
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
