"""Build / refresh the module catalog from live source + destination DBs.

Product algorithm (deterministic, no hard-coded ERP modules required):

1. Discover MySQL base tables + declared FKs + soft FKs (`*_id` → table).
2. Discover Postgres `record_type` rows (code, name, seed_group).
3. Cluster source tables into families using:
   - name prefixes (adaptive: 1–2 tokens when a single token is too global)
   - FK / soft-FK graph merges (Union-Find)
4. Cluster destination record types by meaningful seed_group or code prefix.
5. Align source families ↔ destination families by token/string similarity.
6. Order modules with topological waves from cross-family FKs
   (lookups / prefer_early families first).
7. Optional `modules/rules.json` only affects naming aliases and tunables —
   not a fixed KNS module list.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .config import ROOT, load_settings
from .db import Db
from .modules import CATALOG_PATH, load_catalog, reload_catalog

RULES_PATH = ROOT / "modules" / "rules.json"

DEFAULT_RULES: dict[str, Any] = {
    "stop_tokens": [
        "id", "ids", "the", "and", "for", "of", "to", "by", "in", "on", "at",
        "tbl", "table", "tmp", "temp", "bak", "old", "new", "log", "logs",
        "view", "data", "info", "detail", "details", "master", "masters",
        "ref", "refs", "map", "maps", "hist", "history",
    ],
    "lookup_tokens": [
        "status", "type", "types", "category", "categories", "lookup", "lookups",
        "priority", "mode", "modes", "flag", "flags", "config", "setting", "settings",
    ],
    "display_aliases": {},
    "prefer_early_families": [
        "company", "bank", "country", "state", "district", "city", "currency",
        "status", "lookup", "type", "masters", "common", "commons",
    ],
    "min_family_size": 3,
    "max_family_share": 0.28,
    "soft_fk_min_score": 0.55,
    "align_min_score": 0.22,
}


def load_rules() -> dict[str, Any]:
    rules = dict(DEFAULT_RULES)
    if RULES_PATH.exists():
        try:
            raw = json.loads(RULES_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                rules.update({k: v for k, v in raw.items() if k != "description"})
        except Exception:
            pass
    return rules


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (s or "").lower()).strip("_")


def _tokens(s: str, stop: set[str] | None = None) -> list[str]:
    stop = stop or set()
    return [t for t in _norm(s).split("_") if t and t not in stop and not t.isdigit()]


def _token_set(s: str, stop: set[str] | None = None) -> set[str]:
    return set(_tokens(s, stop))


def _titleize(slug: str, aliases: dict[str, str]) -> str:
    key = _norm(slug)
    if key in aliases:
        return aliases[key]
    # try first token alias
    first = key.split("_")[0] if key else ""
    if first in aliases:
        return aliases[first]
    parts = [p for p in key.split("_") if p]
    if not parts:
        return "Module"
    return " ".join(p.upper() if len(p) <= 3 else p.capitalize() for p in parts)


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


def _seq_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _name_similarity(a: str, b: str, stop: set[str]) -> float:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    score = 0.0
    if na.startswith(nb) or nb.startswith(na):
        score = max(score, 0.82)
    if f"_{nb}_" in f"_{na}_" or f"_{na}_" in f"_{nb}_":
        score = max(score, 0.75)
    score = max(score, _seq_ratio(na, nb))
    score = max(score, _jaccard(_token_set(na, stop), _token_set(nb, stop)))
    # boost shared distinctive stem (ignore stop)
    ta, tb = _tokens(na, stop), _tokens(nb, stop)
    if ta and tb and ta[0] == tb[0]:
        score = max(score, 0.55)
    if len(ta) >= 2 and len(tb) >= 2 and ta[:2] == tb[:2]:
        score = max(score, 0.7)
    return min(score, 1.0)


class UnionFind:
    def __init__(self, items: list[str]):
        self.parent = {i: i for i in items}
        self.rank = {i: 0 for i in items}
        self.size = {i: 1 for i in items}

    def find(self, x: str) -> str:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def components_size_estimate(self, x: str) -> int:
        return self.size[self.find(x)]

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            self.parent[ra] = rb
            self.size[rb] += self.size[ra]
        elif self.rank[ra] > self.rank[rb]:
            self.parent[rb] = ra
            self.size[ra] += self.size[rb]
        else:
            self.parent[rb] = ra
            self.rank[ra] += 1
            self.size[ra] += self.size[rb]

    def components(self) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = defaultdict(list)
        for item in self.parent:
            groups[self.find(item)].append(item)
        return dict(groups)


@dataclass
class Family:
    id: str
    kind: str  # source | destination
    members: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)  # human labels / names
    evidence: list[str] = field(default_factory=list)


def discover_live_schema(settings=None) -> dict[str, Any]:
    settings = settings or load_settings(override=True)
    with Db(settings) as db:
        table_rows = db.mysql_query(
            """
            SELECT table_name AS table_name
            FROM information_schema.tables
            WHERE table_schema = DATABASE() AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        )
        fk_rows = db.mysql_query(
            """
            SELECT
              table_name AS table_name,
              column_name AS column_name,
              referenced_table_name AS referenced_table_name,
              referenced_column_name AS referenced_column_name
            FROM information_schema.key_column_usage
            WHERE table_schema = DATABASE()
              AND referenced_table_name IS NOT NULL
            """
        )
        col_rows = db.mysql_query(
            """
            SELECT table_name AS table_name, column_name AS column_name
            FROM information_schema.columns
            WHERE table_schema = DATABASE()
              AND column_name LIKE '%\\_id'
            """
        )
        rts = db.pg_query(
            """
            SELECT code, name, COALESCE(seed_group, '') AS seed_group
            FROM record_type
            ORDER BY code
            """
        )

    tables: list[str] = []
    for r in table_rows:
        name = str(r.get("table_name") or r.get("TABLE_NAME") or next(iter(r.values())))
        if name.lower().endswith("_view"):
            continue
        tables.append(name)
    table_set = set(tables)

    fks: list[dict[str, str]] = []
    for r in fk_rows:
        src = str(r.get("table_name") or r.get("TABLE_NAME") or "")
        dst = str(r.get("referenced_table_name") or r.get("REFERENCED_TABLE_NAME") or "")
        col = str(r.get("column_name") or r.get("COLUMN_NAME") or "")
        if src in table_set and dst in table_set:
            fks.append({"from": src, "to": dst, "column": col, "kind": "declared"})

    # Soft FKs from *_id columns when referenced table exists
    for r in col_rows:
        src = str(r.get("table_name") or r.get("TABLE_NAME") or "")
        col = str(r.get("column_name") or r.get("COLUMN_NAME") or "")
        if src not in table_set:
            continue
        base = col.lower()
        if not base.endswith("_id"):
            continue
        stem = base[:-3]
        candidates = [stem, stem.rstrip("s"), stem + "s"]
        # common patterns: employee_id → employee / employees
        for cand in candidates:
            if cand in table_set and cand != src:
                fks.append({"from": src, "to": cand, "column": col, "kind": "soft"})
                break
            # try without module prefix noise: foo_bar_id → bar
            if "_" in stem:
                short = stem.split("_")[-1]
                for cand2 in (short, short.rstrip("s"), short + "s"):
                    if cand2 in table_set and cand2 != src:
                        fks.append({"from": src, "to": cand2, "column": col, "kind": "soft"})
                        break

    # de-dupe FK edges
    seen = set()
    uniq_fks = []
    for e in fks:
        key = (e["from"], e["to"], e["column"], e["kind"])
        if key in seen:
            continue
        seen.add(key)
        uniq_fks.append(e)

    return {
        "mysql_database": settings.mysql_database,
        "pg_database": settings.pg_database,
        "mysql_host": settings.mysql_host,
        "pg_host": settings.pg_host,
        "tables": tables,
        "foreign_keys": uniq_fks,
        "record_types": [
            {
                "code": r.get("code"),
                "name": r.get("name"),
                "seed_group": r.get("seed_group") or "",
            }
            for r in rts
            if r.get("code")
        ],
    }


def _prefix_key(name: str, token_freq: Counter, n_tables: int, rules: dict[str, Any], stop: set[str]) -> str:
    toks = _tokens(name, stop)
    if not toks:
        return _norm(name) or "other"
    max_share = float(rules.get("max_family_share") or 0.28)
    t0 = toks[0]
    share = (token_freq[t0] / n_tables) if n_tables else 1.0
    # If first token is global (e.g. acc_* everywhere), prefer 2-token family
    if share > max_share and len(toks) >= 2:
        return f"{t0}_{toks[1]}"
    # Rare first tokens still form a family of one until merged via FK
    return t0


def _cluster_source_tables(tables: list[str], fks: list[dict[str, str]], rules: dict[str, Any]) -> list[Family]:
    """Cluster by adaptive name prefix. Declared FKs may merge nearby families;
    soft FKs are NOT used for merging (only later for wave/depends)."""
    stop = set(rules.get("stop_tokens") or [])
    min_size = int(rules.get("min_family_size") or 3)
    n = len(tables)
    token_freq: Counter = Counter()
    for t in tables:
        toks = _tokens(t, stop)
        if toks:
            token_freq[toks[0]] += 1

    prefix_of: dict[str, str] = {t: _prefix_key(t, token_freq, n, rules, stop) for t in tables}
    uf = UnionFind(tables)

    # If a 1-token family is huge (e.g. crm_*), force 2-token subdivision in prefix_of
    max_merge = max(12, int(n * 0.08))
    oversized_prefixes = {p for p, members in Counter(prefix_of.values()).items() if members > max_merge}
    if oversized_prefixes:
        for t in tables:
            p = prefix_of[t]
            if p not in oversized_prefixes:
                continue
            toks = _tokens(t, stop)
            if len(toks) >= 2:
                prefix_of[t] = f"{toks[0]}_{toks[1]}"

    by_prefix: dict[str, list[str]] = defaultdict(list)
    for t, p in prefix_of.items():
        by_prefix[p].append(t)
    for members in by_prefix.values():
        if len(members) < 2:
            continue
        root = members[0]
        for m in members[1:]:
            uf.union(root, m)

    # Declared FKs only: merge when prefixes share a root token
    for e in fks:
        if e.get("kind") != "declared":
            continue
        a, b = e["from"], e["to"]
        if a not in uf.parent or b not in uf.parent:
            continue
        # skip merge if it would create an oversized component
        if uf.components_size_estimate(a) + uf.components_size_estimate(b) > max_merge:
            continue
        pa, pb = prefix_of.get(a, ""), prefix_of.get(b, "")
        related = pa == pb or pa.split("_")[0] == pb.split("_")[0]
        if related or _name_similarity(a, b, stop) >= 0.72:
            uf.union(a, b)

    components = uf.components()
    families: list[Family] = []
    for _root, members in components.items():
        members = sorted(members)
        # If a component is huge, split back by prefix inside it
        if len(members) > max_merge:
            sub: dict[str, list[str]] = defaultdict(list)
            for m in members:
                sub[prefix_of[m]].append(m)
            chunks = list(sub.values())
        else:
            chunks = [members]
        for chunk in chunks:
            pref_counts = Counter(prefix_of[m] for m in chunk)
            dominant = pref_counts.most_common(1)[0][0]
            fam_id = f"src_{_norm(dominant)}"
            member_set = set(chunk)
            internal = sum(
                1
                for e in fks
                if e["from"] in member_set and e["to"] in member_set and e.get("kind") == "declared"
            )
            families.append(
                Family(
                    id=fam_id,
                    kind="source",
                    members=sorted(chunk),
                    labels=[dominant],
                    evidence=[f"prefix:{dominant}", f"size:{len(chunk)}", f"declared_internal_fks:{internal}"],
                )
            )

    families = _merge_small_families(families, min_size=min_size, stop=stop, max_result_size=max_merge)
    return families


def _merge_small_families(
    families: list[Family],
    min_size: int,
    stop: set[str],
    max_result_size: int = 80,
) -> list[Family]:
    if not families:
        return families
    families = sorted(families, key=lambda f: (-len(f.members), f.id))
    large = [f for f in families if len(f.members) >= min_size]
    small = [f for f in families if len(f.members) < min_size]
    if not large:
        return families

    def fam_tokens(f: Family) -> set[str]:
        toks: set[str] = set()
        for m in f.members[:100]:
            toks |= _token_set(m, stop)
        for lab in f.labels:
            toks |= _token_set(lab, stop)
        return toks

    large_toks = {f.id: fam_tokens(f) for f in large}
    for s in small:
        st = fam_tokens(s)
        best = None
        best_score = 0.0
        for L in large:
            if len(L.members) + len(s.members) > max_result_size:
                continue
            sc = _jaccard(st, large_toks[L.id])
            for lab in s.labels:
                for lab2 in L.labels:
                    sc = max(sc, _name_similarity(lab, lab2, stop))
            if sc > best_score:
                best_score = sc
                best = L
        # require stronger similarity so we don't glue unrelated leftovers
        if best and best_score >= 0.34:
            best.members = sorted(set(best.members) | set(s.members))
            best.evidence.append(f"absorbed:{s.id}:{best_score:.2f}")
            large_toks[best.id] = fam_tokens(best)
        else:
            large.append(s)
            large_toks[s.id] = st

    out: list[Family] = []
    used: set[str] = set()
    for f in large:
        base = f.id
        fid = base
        i = 2
        while fid in used:
            fid = f"{base}_{i}"
            i += 1
        used.add(fid)
        f.id = fid
        out.append(f)
    return out


def _cluster_destination_types(record_types: list[dict[str, Any]], rules: dict[str, Any]) -> list[Family]:
    stop = set(rules.get("stop_tokens") or [])
    min_size = int(rules.get("min_family_size") or 3)
    max_share = float(rules.get("max_family_share") or 0.28)
    n = max(len(record_types), 1)

    # Prefer seed_group only when it is discriminative
    seed_counts = Counter((r.get("seed_group") or "").strip() or "Other" for r in record_types)
    useful_seeds = {
        s
        for s, c in seed_counts.items()
        if s.lower() not in {"", "other", "commons", "general", "common", "default"}
        and c >= min_size
        and (c / n) <= max_share
    }

    token_freq: Counter = Counter()
    for r in record_types:
        toks = _tokens(str(r.get("code") or ""), stop)
        if toks:
            token_freq[toks[0]] += 1

    buckets: dict[str, Family] = {}
    for r in record_types:
        code = str(r.get("code") or "")
        name = str(r.get("name") or code)
        seed = (r.get("seed_group") or "").strip()
        if seed in useful_seeds:
            key = f"dst_seed_{_norm(seed)}"
            label = seed
        else:
            toks = _tokens(code, stop)
            if not toks:
                key = "dst_other"
                label = "other"
            else:
                t0 = toks[0]
                share = token_freq[t0] / n
                if share > max_share and len(toks) >= 2:
                    pref = f"{t0}_{toks[1]}"
                else:
                    pref = t0
                key = f"dst_{_norm(pref)}"
                label = pref
        fam = buckets.get(key)
        if not fam:
            fam = Family(id=key, kind="destination", members=[], labels=[label], evidence=[])
            buckets[key] = fam
        fam.members.append(code)
        if name and name not in fam.labels:
            fam.labels.append(name)

    families = list(buckets.values())
    # Dest families: allow larger than source, but still absorb carefully
    families = _merge_small_families(
        families, min_size=min_size, stop=stop, max_result_size=max(40, int(n * 0.25))
    )
    return families


def _root_label(fam: Family) -> str:
    if fam.labels:
        toks = _tokens(fam.labels[0], set())
        if toks:
            return toks[0]
    if fam.members:
        toks = _tokens(fam.members[0], set())
        if toks:
            return toks[0]
    return ""


def _synonym_hit(a: str, b: str, synonyms: dict[str, list[str]]) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    return b in set(synonyms.get(a) or []) or a in set(synonyms.get(b) or [])


def _family_similarity(
    a: Family,
    b: Family,
    stop: set[str],
    synonyms: dict[str, list[str]] | None = None,
) -> float:
    """Balanced similarity: token overlap + coverage + size fit + synonym roots."""
    synonyms = synonyms or {}
    a_labs: set[str] = set()
    b_labs: set[str] = set()
    for x in a.members[:120] + a.labels:
        a_labs |= _token_set(x, stop)
    for x in b.members[:120] + b.labels:
        b_labs |= _token_set(x, stop)
    jacc = _jaccard(a_labs, b_labs)

    am = a.members[:60]
    bm = b.members[:60]
    if not am or not bm:
        base = jacc
    else:
        best = 0.0
        matched_b = 0
        for y in bm:
            local_best = 0.0
            for x in am:
                local_best = max(local_best, _name_similarity(x, y, stop))
            best = max(best, local_best)
            if local_best >= 0.5:
                matched_b += 1
        coverage = matched_b / len(bm)

        matched_a = 0
        for x in am:
            if any(_name_similarity(x, y, stop) >= 0.5 for y in bm):
                matched_a += 1
        coverage_a = matched_a / len(am)

        size_fit = min(len(a.members), len(b.members)) / max(len(a.members), len(b.members))
        base = (0.22 * jacc) + (0.18 * best) + (0.28 * coverage) + (0.14 * coverage_a) + (0.18 * size_fit)

    ra, rb = _root_label(a), _root_label(b)
    if ra and rb and ra == rb:
        base = min(1.0, base + 0.28)
    elif _synonym_hit(ra, rb, synonyms):
        base = min(1.0, base + 0.22)
    return min(base, 1.0)


def _align_families(
    source: list[Family],
    dest: list[Family],
    rules: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[Family], list[Family]]:
    stop = set(rules.get("stop_tokens") or [])
    min_align = float(rules.get("align_min_score") or 0.22)
    synonyms = { _norm(k): [_norm(x) for x in (v or [])] for k, v in (rules.get("family_synonyms") or {}).items() }

    scores: list[tuple[float, int, int]] = []
    for i, s in enumerate(source):
        for j, d in enumerate(dest):
            sc = _family_similarity(s, d, stop, synonyms=synonyms)
            if sc >= min_align:
                scores.append((sc, i, j))
    scores.sort(reverse=True)

    used_s: set[int] = set()
    used_d: set[int] = set()
    pairs: list[dict[str, Any]] = []
    for sc, i, j in scores:
        if i in used_s or j in used_d:
            continue
        used_s.add(i)
        used_d.add(j)
        pairs.append({"score": round(sc, 3), "source": source[i], "dest": dest[j]})

    leftover_s = [s for i, s in enumerate(source) if i not in used_s]
    leftover_d = [d for j, d in enumerate(dest) if j not in used_d]
    return pairs, leftover_s, leftover_d


def _rollup_families_by_root(families: list[Family], rules: dict[str, Any]) -> list[Family]:
    """Collapse unaligned source families that share the same root token.

    Unaligned families have no destination match yet — a single source-only
    module per root is much clearer in the product UI than dozens of fragments.
    """
    if not families:
        return families
    buckets: dict[str, list[Family]] = defaultdict(list)
    for f in families:
        root = _root_label(f) or f.id
        buckets[root].append(f)

    out: list[Family] = []
    for root, group in buckets.items():
        if len(group) == 1:
            out.append(group[0])
            continue
        members: list[str] = []
        for g in group:
            members.extend(g.members)
        out.append(
            Family(
                id=f"src_{_norm(root)}",
                kind="source",
                members=sorted(set(members)),
                labels=[root],
                evidence=[
                    f"rollup_root:{root}",
                    f"rolled_families:{len(group)}",
                    f"size:{len(set(members))}",
                ],
            )
        )
    return out


def _is_lookup_family(fam: Family, rules: dict[str, Any]) -> bool:
    lookup_tokens = set(rules.get("lookup_tokens") or [])
    stop = set(rules.get("stop_tokens") or [])
    hits = 0
    for m in fam.members:
        toks = set(_tokens(m, stop))
        if toks & lookup_tokens:
            hits += 1
    return hits >= max(1, len(fam.members) // 3)


def _compute_waves(
    modules: list[dict[str, Any]],
    table_to_module: dict[str, str],
    fks: list[dict[str, str]],
    rules: dict[str, Any],
) -> None:
    """Assign wave + depends_on_modules using cross-module FK topology."""
    ids = [m["id"] for m in modules]
    edges: set[tuple[str, str]] = set()  # from_module depends on to_module
    for e in fks:
        a = table_to_module.get(e["from"])
        b = table_to_module.get(e["to"])
        if not a or not b or a == b:
            continue
        # a references b ⇒ a depends on b
        edges.add((a, b))

    prefer = {_norm(x) for x in (rules.get("prefer_early_families") or [])}
    by_id = {m["id"]: m for m in modules}

    # Kahn topological layers; prefer_early / lookup get priority within layer
    indeg = {i: 0 for i in ids}
    outs: dict[str, list[str]] = defaultdict(list)
    for a, b in edges:
        # edge a→b means a depends on b; for topo on "must come first", reverse:
        # b should come before a
        outs[b].append(a)
        indeg[a] = indeg.get(a, 0) + 1
        indeg.setdefault(b, indeg.get(b, 0))

    def priority(mid: str) -> tuple:
        m = by_id[mid]
        early = 0
        for tok in _tokens(mid, set()) + _tokens(m.get("name", ""), set()):
            if tok in prefer:
                early = 1
                break
        lookup = 1 if "lookup" in mid or "status" in mid else 0
        return (-early, -lookup, len(m.get("source_tables") or []), mid)

    wave = 0
    remaining = set(ids)
    while remaining:
        layer = [i for i in remaining if indeg.get(i, 0) == 0]
        if not layer:
            # cycle break: pick lowest priority dependency count
            layer = [min(remaining, key=lambda i: (indeg.get(i, 0), i))]
        layer.sort(key=priority)
        for mid in layer:
            by_id[mid]["wave"] = wave
            deps = sorted({b for a, b in edges if a == mid and b in by_id})
            by_id[mid]["depends_on_modules"] = deps
            remaining.remove(mid)
            for nxt in outs.get(mid, []):
                indeg[nxt] = max(0, indeg.get(nxt, 0) - 1)
        wave += 1


def build_catalog_from_schema(schema: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    previous = previous or {}
    rules = load_rules()
    stop = set(rules.get("stop_tokens") or [])
    aliases = { _norm(k): v for k, v in (rules.get("display_aliases") or {}).items() }
    prev_by_id = {m["id"]: m for m in (previous.get("modules") or []) if m.get("id")}

    tables = list(schema.get("tables") or [])
    fks = list(schema.get("foreign_keys") or [])
    record_types = list(schema.get("record_types") or [])
    rt_by_code = {r["code"]: r for r in record_types if r.get("code")}

    source_families = _cluster_source_tables(tables, fks, rules)
    dest_families = _cluster_destination_types(record_types, rules)
    pairs, leftover_s, leftover_d = _align_families(source_families, dest_families, rules)
    leftover_s = _rollup_families_by_root(leftover_s, rules)

    modules: list[dict[str, Any]] = []
    table_to_module: dict[str, str] = {}
    used_ids: set[str] = set()

    def alloc_id(base: str) -> str:
        slug = _norm(base) or "module"
        slug = slug[:48]
        fid = slug
        i = 2
        while fid in used_ids:
            fid = f"{slug}_{i}"
            i += 1
        used_ids.add(fid)
        return fid

    def add_module(
        *,
        base_id: str,
        name: str,
        source_tables: list[str],
        dest_codes: list[str],
        confidence: float,
        evidence: list[str],
        description: str = "",
    ) -> dict[str, Any]:
        mid = alloc_id(base_id)
        old = prev_by_id.get(mid) or {}
        # also try previous match by overlapping tables
        if not old:
            for pm in prev_by_id.values():
                overlap = set(pm.get("source_tables") or []) & set(source_tables)
                if overlap and len(overlap) >= max(1, min(3, len(source_tables) // 4)):
                    old = pm
                    break
        rts = []
        for code in sorted(set(dest_codes)):
            r = rt_by_code.get(code) or {"code": code, "name": code, "seed_group": ""}
            rts.append(
                {
                    "code": r.get("code") or code,
                    "name": r.get("name") or code,
                    "seed_group": r.get("seed_group") or "",
                }
            )
        src = sorted(set(source_tables))
        # confidence-based status default
        status = old.get("status") or "pending"
        mod = {
            "id": mid,
            "name": old.get("name") or name,
            "wave": 0,
            "description": old.get("description") or description or f"Auto-detected family aligned at confidence {confidence:.2f}.",
            "status": status,
            "notes": old.get("notes") or "",
            "depends_on_modules": [],
            "depends_on_module_names": [],
            "source_table_count": len(src),
            "source_tables": src,
            "destination_record_types": rts,
            "table_prerequisites": old.get("table_prerequisites") or {},
            "detection": {
                "confidence": round(confidence, 3),
                "evidence": evidence[:12],
                "algorithm": "fk_prefix_align_v2",
            },
        }
        for t in src:
            table_to_module[t] = mid
        modules.append(mod)
        return mod

    # Aligned pairs → modules
    for pair in pairs:
        s: Family = pair["source"]
        d: Family = pair["dest"]
        conf = float(pair["score"])
        label = d.labels[0] if d.labels else (s.labels[0] if s.labels else s.id)
        name = _titleize(label, aliases)
        base = _norm(label) or s.id.replace("src_", "")
        evidence = [
            f"align_score:{conf:.3f}",
            f"source_family:{s.id}",
            f"dest_family:{d.id}",
            *s.evidence[:3],
            *d.evidence[:3],
        ]
        if _is_lookup_family(s, rules) or _is_lookup_family(d, rules):
            evidence.append("lookupish:true")
        add_module(
            base_id=base,
            name=name,
            source_tables=s.members,
            dest_codes=d.members,
            confidence=conf,
            evidence=evidence,
            description=f"Source family `{s.labels[0] if s.labels else s.id}` aligned to destination `{label}`.",
        )

    # Leftover source families
    for s in leftover_s:
        label = s.labels[0] if s.labels else s.id
        name = _titleize(label, aliases)
        # If no dest alignment, still create module for migration planning
        add_module(
            base_id=f"src_{label}",
            name=name if name != "Module" else f"Source: {label}",
            source_tables=s.members,
            dest_codes=[],
            confidence=0.15,
            evidence=[f"unaligned_source:{s.id}", *s.evidence[:4]],
            description="Source tables clustered together but no strong destination family match yet.",
        )

    # Leftover destination families
    for d in leftover_d:
        label = d.labels[0] if d.labels else d.id
        name = _titleize(label, aliases)
        add_module(
            base_id=f"dst_{label}",
            name=name if name != "Module" else f"Destination: {label}",
            source_tables=[],
            dest_codes=d.members,
            confidence=0.15,
            evidence=[f"unaligned_destination:{d.id}", *d.evidence[:4]],
            description="Destination record types clustered together but no strong source family match yet.",
        )

    # Any tables missed (shouldn't happen) → catch-all
    missing = [t for t in tables if t not in table_to_module]
    if missing:
        add_module(
            base_id="unassigned_source",
            name="Unassigned source tables",
            source_tables=missing,
            dest_codes=[],
            confidence=0.05,
            evidence=["catch_all:true"],
            description="Tables that did not enter any cluster.",
        )

    _compute_waves(modules, table_to_module, fks, rules)

    name_by_id = {m["id"]: m["name"] for m in modules}
    for m in modules:
        deps = [d for d in m.get("depends_on_modules") or [] if d in name_by_id and d != m["id"]]
        m["depends_on_modules"] = deps
        m["depends_on_module_names"] = [name_by_id[d] for d in deps]

    modules.sort(key=lambda m: (m.get("wave", 99), -(m.get("detection", {}) or {}).get("confidence", 0), m.get("id", "")))

    aligned = len(pairs)
    avg_conf = round(sum(p["score"] for p in pairs) / aligned, 3) if aligned else 0.0
    approach = {
        "model": "EAV into existing public tables only (record_type/field/data_record/data_value)",
        "steps": [
            "1. Configure source MySQL + destination Postgres.",
            "2. Rebuild modules (FK + name-family clustering, then source↔destination alignment).",
            "3. Review wave order (cross-module FK topology) and migrate lower waves first.",
            "4. Map each table → record type, validate, then migrate (idempotent via legacy_mysql_id).",
        ],
        "order_rule": "Lower wave first. Waves come from cross-module foreign keys; lookups/shared masters prefer earlier waves.",
        "dependency_rule": "depends_on_modules is derived from MySQL FK / soft-FK edges that cross module boundaries.",
        "detection_algorithm": "fk_prefix_align_v2",
    }

    return {
        "version": 3,
        "meta": {
            "mysql_database": schema.get("mysql_database"),
            "pg_database": schema.get("pg_database"),
            "mysql_host": schema.get("mysql_host"),
            "pg_host": schema.get("pg_host"),
            "built_at": datetime.now(timezone.utc).isoformat(),
            "source": "live_databases",
            "algorithm": "fk_prefix_align_v2",
            "mysql_table_count": len(tables),
            "postgres_record_type_count": len(record_types),
            "declared_fk_count": sum(1 for e in fks if e.get("kind") == "declared"),
            "soft_fk_count": sum(1 for e in fks if e.get("kind") == "soft"),
            "source_family_count": len(source_families),
            "destination_family_count": len(dest_families),
            "aligned_family_pairs": aligned,
            "avg_alignment_confidence": avg_conf,
            "module_count": len(modules),
            "unaligned_source_families": len(leftover_s),
            "unaligned_destination_families": len(leftover_d),
        },
        "approach": approach,
        "modules": modules,
    }


def rebuild_catalog_from_databases(settings=None) -> dict[str, Any]:
    """Discover live schema and write modules/catalog.json."""
    settings = settings or load_settings(override=True)
    previous = load_catalog()
    schema = discover_live_schema(settings)
    catalog = build_catalog_from_schema(schema, previous=previous)
    CATALOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CATALOG_PATH.write_text(json.dumps(catalog, indent=2), encoding="utf-8")
    reload_catalog()
    return catalog


def catalog_matches_settings(settings=None) -> bool:
    settings = settings or load_settings(override=True)
    meta = load_catalog().get("meta") or {}
    if not meta:
        return False
    return (
        meta.get("mysql_database") == settings.mysql_database
        and meta.get("pg_database") == settings.pg_database
        and meta.get("mysql_host") == settings.mysql_host
        and meta.get("pg_host") == settings.pg_host
    )
