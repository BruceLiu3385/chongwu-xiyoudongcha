import re
from collections import defaultdict
from html import unescape
from unicodedata import normalize
from urllib.parse import parse_qs, urlsplit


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

IT_DEPARTMENTS = {
    "amazon-devices": "12598749031",
    "appliances": "14437356031",
    "audible": "17941650031",
    "automotive": "1571280031",
    "baby": "1571286031",
    "beauty": "6198082031",
    "digital-text": "818937031",
    "dvd": "412606031",
    "electronics": "412609031",
    "fashion": "5512286031",
    "garden": "635016031",
    "gift-cards": "3557017031",
    "grocery": "6198092031",
    "handmade": "9699425031",
    "hpc": "1571289031",
    "industrial": "5866068031",
    "kitchen": "524015031",
    "lighting": "1571292031",
    "mobile-apps": "1661660031",
    "software": "412612031",
    "toys": "523997031",
    "videogames": "412603031",
}

DEPARTMENTS = {
    "US": US_DEPARTMENTS,
    "IT": IT_DEPARTMENTS,
    "AU": {"amazon-devices": "4974331051", "audible": "3969341051", "computers": "4851683051",
           "grocery": "5547635051"},
    "CA": {"amazon-devices": "16333543011", "mobile-apps": "6386371011", "beauty": "6205124011",
           "fashion": "21204935011", "grocery": "6967215011"},
    "DE": {"amazon-devices": "12598632031", "handmade": "9699311031"},
    "ES": {"automotive": "1951051031", "amazon-devices": "12598806031", "handmade": "9699482031",
           "industrial": "5866088031"},
    "FR": {"amazon-devices": "12598689031", "mobile-apps": "1661654031", "gift-cards": "2524127031",
           "baby": "206617031", "kitchen": "57004031", "dvd": "405322", "handmade": "9699368031",
           "lighting": "213080031", "industrial": "5866109031"},
    # This storefront snapshot uses English names even for Japanese child classes.
    "JP": {"amazon-devices": "4976279051", "digital-text": "2250738051", "instant-video": "2351649051",
           "mobile-apps": "2381130051", "english-books": "52033011", "dvd": "561958", "videogames": "637394",
           "software": "637392", "computers": "2127209051", "electronics": "3210981", "office-products": "86731051",
           "kitchen": "3828871", "hpc": "160384011", "beauty": "52374051", "food-beverage": "57239051",
           "baby": "344845011", "fashion": "2229202051", "toys": "13299531", "hobby": "2277721051",
           "automotive": "2017304051", "diy": "2016929051", "appliances": "2277724051", "gift-cards": "2351652051",
           "industrial": "3445393051"},
    "MX": {"automotive": "13848848011", "amazon-devices": "16333429011", "handmade": "16566964011",
           "industrial": "11076223011", "toys": "11260442011"},
    "UK": {"amazon-devices": "12598575031", "baby": "59624031", "automotive": "248877031",
           "handmade": "9699254031", "industrial": "5866054031", "kitchen": "11052681"},
}
STOREFRONTS = {
    "US": "amazon.com", "CA": "amazon.ca", "MX": "amazon.com.mx", "BR": "amazon.com.br",
    "UK": "amazon.co.uk", "DE": "amazon.de", "ES": "amazon.es", "IT": "amazon.it",
    "FR": "amazon.fr", "JP": "amazon.co.jp", "AU": "amazon.com.au", "SA": "amazon.sa",
    "AE": "amazon.ae",
}
SNAPSHOT_MARKETS = frozenset(STOREFRONTS)
HOME_KITCHEN_ID = "1055398"
KITCHEN_DINING_ID = "284507"
NUMERIC_ID = re.compile(r"[0-9]{1,32}\Z")
MAX_DISTINCT_NODE_LABELS = 3


def snapshot_url(country):
    if country not in SNAPSHOT_MARKETS:
        raise ValueError("No storefront category snapshot is configured for this marketplace.")
    return f"https://sellermagnet-api.com/static/data/{country}.json"


def _is_amazon_category_link(url, category_id, country):
    if not isinstance(url, str):
        return False
    domain = STOREFRONTS[country]
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.hostname not in {domain, f"www.{domain}"}
                or parts.port not in {None, 443} or parts.username is not None):
            return False
        path = parts.path.lower().strip("/").split("/")
        if path in (["b"], ["gp", "browse"]) and NUMERIC_ID.fullmatch(category_id):
            return parse_qs(parts.query, keep_blank_values=True, max_num_fields=16).get("node") == [category_id]
    except ValueError:
        return False
    return ("zgbs" in path or "bestsellers" in path) and path[-1] == category_id


def _subcategories(entry):
    children = entry.get("Subcategories")
    return children if isinstance(children, list) else ()


def _label_key(value):
    return " ".join(normalize("NFKC", unescape(value)).casefold().split())


def _reused_node_ids(data, country):
    # The source sometimes labels a single catch-all link as many departments,
    # with unrelated children beneath each occurrence of the same numeric ID.
    labels = defaultdict(set)
    pending = list(data)
    while pending:
        entry = pending.pop()
        if not isinstance(entry, dict):
            continue
        pending.extend(_subcategories(entry))
        node_id, name = entry.get("CategoryId"), entry.get("CategoryName")
        if (isinstance(node_id, str) and NUMERIC_ID.fullmatch(node_id)
                and isinstance(name, str) and (key := _label_key(name))
                and _is_amazon_category_link(entry.get("CategoryLink"), node_id, country)):
            labels[node_id].add(key)
    return {node_id for node_id, names in labels.items() if len(names) > MAX_DISTINCT_NODE_LABELS}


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


def snapshot_edges(data, roots, *, country="US", verified_edges=None):
    """Read storefront links from the optional seller snapshot as parent edges.

    ``roots`` identifies Amazon's canonical departments for this marketplace.
    The US kitchen slug supplies Kitchen & Dining under Home & Kitchen.
    Empty vendor listings do not establish that an Amazon node is a leaf.
    The optional verified edges have priority when checking for graph cycles.
    """
    if country not in SNAPSHOT_MARKETS:
        raise ValueError("No storefront category snapshot is configured for this marketplace.")
    if not isinstance(data, list):
        raise ValueError("The Amazon category snapshot must contain a department list.")

    official_ids = set()
    official_labels = defaultdict(set)
    for node_id, name in roots:
        official_ids.add(node_id)
        official_labels[_label_key(name)].add(node_id)
    reused_ids = _reused_node_ids(data, country)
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
                    or child in ancestors or child in official_ids or child in reused_ids
                    or not isinstance(raw_name, str)
                    or not _is_amazon_category_link(entry.get("CategoryLink"), child, country)):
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
        if not isinstance(slug, str) or not _is_amazon_category_link(entry.get("CategoryLink"), slug, country):
            continue
        parent = slug if slug in official_ids else DEPARTMENTS.get(country, {}).get(slug)
        name = entry.get("CategoryName")
        if parent is None and country not in {"US", "IT"} and isinstance(name, str):
            matches = official_labels.get(_label_key(name), ())
            if len(matches) == 1:
                parent = next(iter(matches))
        if parent in official_ids:
            visit(parent, _subcategories(entry), {parent})
        elif country == "US" and slug == "kitchen" and HOME_KITCHEN_ID in official_ids:
            visit(KITCHEN_DINING_ID, _subcategories(entry), {HOME_KITCHEN_ID, KITCHEN_DINING_ID})

    return edges
