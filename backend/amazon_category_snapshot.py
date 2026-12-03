import re
from urllib.parse import urlsplit


SNAPSHOT_URL = "https://sellermagnet-api.com/static/data/US.json"

# The snapshot's top-level Best Sellers URLs use slugs. The corresponding
# Amazon numeric department IDs come from the separate official root catalog.
US_DEPARTMENTS = {
    "arts-crafts": "2617941011",
    "automotive": "15684181",
    "baby-products": "165796011",
    "beauty": "3760911",
    "digital-music": "163856011",
    "digital-text": "133140011",
    "electronics": "172282",
    "hpc": "3760901",
    "industrial": "16310091",
    "movies-tv": "2625373011",
    "music": "5174",
    "pets": "2619533011",
    "software": "229534",
    "sporting": "3375251",
    "stripbooks": "283155",
    "tools": "228013",
    "toys-and-games": "165793011",
    "videogames": "468642",
}

HOME_KITCHEN_ID = "1055398"
KITCHEN_DINING_ID = "284507"
NUMERIC_ID = re.compile(r"[0-9]{1,32}\Z")


def _is_amazon_category_link(url, category_id):
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    path = parts.path.lower().strip("/").split("/")
    return (parts.scheme == "https" and parts.hostname in {"www.amazon.com", "amazon.com"}
            and ("zgbs" in path or "bestsellers" in path) and path[-1] == category_id)


def _subcategories(entry):
    children = entry.get("Subcategories")
    return children if isinstance(children, list) else ()


def _closes_cycle(edges, parent, child):
    found = set()
    pending = [child]
    while pending:
        node = pending.pop()
        if node == parent:
            return True
        if node not in found:
            found.add(node)
            pending.extend(edges.get(node, ()))
    return False


def snapshot_edges(data, roots, *, verified_edges=None):
    """Read storefront links from the optional seller snapshot as parent edges.

    ``roots`` identifies Amazon's canonical US departments. The kitchen slug
    supplies the separately verified Kitchen & Dining branch under Home & Kitchen.
    Empty vendor listings do not establish that an Amazon node is a leaf.
    The optional verified edges have priority when checking for graph cycles.
    """
    if not isinstance(data, list):
        raise ValueError("The Amazon category snapshot must contain a department list.")

    official_ids = {node_id for node_id, _ in roots}
    edges = {}
    cycle_graph = {parent: set(children) for parent, children in (verified_edges or {}).items()}

    def visit(parent, entries, ancestors):
        if len(ancestors) > 64:
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            child = entry.get("CategoryId")
            raw_name = entry.get("CategoryName")
            if (not isinstance(child, str) or not NUMERIC_ID.fullmatch(child)
                    or child in ancestors or child in official_ids
                    or not isinstance(raw_name, str)
                    or not _is_amazon_category_link(entry.get("CategoryLink"), child)):
                continue
            name = " ".join(raw_name.split())
            if not name or len(name) > 400 or _closes_cycle(cycle_graph, parent, child):
                continue
            edges.setdefault(parent, {}).setdefault(child, name)
            cycle_graph.setdefault(parent, set()).add(child)
            visit(child, _subcategories(entry), ancestors | {child})

    for entry in data:
        if not isinstance(entry, dict):
            continue
        slug = entry.get("CategoryId")
        if not isinstance(slug, str) or not _is_amazon_category_link(entry.get("CategoryLink"), slug):
            continue
        parent = US_DEPARTMENTS.get(slug)
        if parent in official_ids:
            visit(parent, _subcategories(entry), {parent})
        elif slug == "kitchen" and HOME_KITCHEN_ID in official_ids:
            visit(KITCHEN_DINING_ID, _subcategories(entry), {HOME_KITCHEN_ID, KITCHEN_DINING_ID})

    return edges
