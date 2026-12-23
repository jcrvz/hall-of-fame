"""One-shot script to build venues_v3.json from verified OpenAlex source IDs."""
import json, os, requests, time
from pathlib import Path

HERE = Path(__file__).parent

def fetch(source_id: str) -> dict:
    url = f"https://api.openalex.org/sources/{source_id}"
    r = requests.get(url, params={"mailto": os.environ.get("OPENALEX_MAILTO", "")}, timeout=30)
    r.raise_for_status()
    return r.json()

# ── Hand-curated list: source_id → canonical key name ─────────────────────
# IDs verified from prior OpenAlex queries + cross-referenced with journal homepages.
VENUES = {
    # ── IEEE (CIS portfolio) ──────────────────────────────────────────────
    "S93787993":   "IEEE Transactions on Evolutionary Computation",
    "S134177497":  "IEEE Transactions on Fuzzy Systems",
    "S4210175523": "IEEE Transactions on Neural Networks and Learning Systems",
    "S4210210251": "IEEE Transactions on Emerging Topics in Computational Intelligence",
    "S4210191041": "IEEE Transactions on Cybernetics",
    "S104797584":  "IEEE Computational Intelligence Magazine",
    "S4210169448": "IEEE Transactions on Artificial Intelligence",
    "S4210209078": "IEEE Transactions on Systems, Man, and Cybernetics: Systems",
    "S2488537894": "IEEE Transactions on Cognitive and Developmental Systems",
    "S104780363":  "IEEE Transactions on Affective Computing",
    # ── Evolutionary / Swarm / EC ─────────────────────────────────────────
    "S2764346689": "Swarm and Evolutionary Computation",
    "S47930974":   "Genetic Programming and Evolvable Machines",
    "S149828480":  "Natural Computing",
    "S182392644":  "Evolutionary Intelligence",
    "S125629831":  "Memetic Computing",
    # ── Fuzzy / Soft computing ────────────────────────────────────────────
    "S140556538":  "Applied Soft Computing",
    "S45693802":   "Neurocomputing",       # soft-computing category in Elsevier
    "S33368595":   "International Journal of Approximate Reasoning",
    "S169411308":  "Fuzzy Sets and Systems",
    # ── Neural networks ───────────────────────────────────────────────────
    "S147897268":  "Neural Computing and Applications",
    "S140962798":  "Neural Processing Letters",
    "S4210188800": "Connection Science",
    # ── Optimization / Metaheuristics ─────────────────────────────────────
    "S111418578":  "Journal of Heuristics",
    "S115925768":  "Journal of Global Optimization",
    "S12647387":   "Optimization Letters",
    # ── Knowledge / applied AI ────────────────────────────────────────────
    "S10169007":   "Knowledge-Based Systems",
    "S900972176":  "Engineering Applications of Artificial Intelligence",
    "S13144211":   "Expert Systems with Applications",
    "S74726891":   "Applied Intelligence",
    "S122814990":  "Artificial Intelligence Review",
    "S139930977":  "Journal of Artificial Intelligence Research",
    "S190680769":  "International Journal of Computational Intelligence Systems",
    "S2764999920": "International Journal of Machine Learning and Cybernetics",
    # ── Neural networks (additional) ──────────────────────────────────────
    "S123019304":  "Neural Networks",
    "S42080949":   "IEEE Transactions on Neural Networks",        # predecessor to TNNLS
    # ── Soft computing / fuzzy (additional) ──────────────────────────────
    "S65753830":   "Soft Computing",
    # ── Swarm ─────────────────────────────────────────────────────────────
    "S120411249":  "Swarm Intelligence",
    # ── Broadly applied / knowledge ───────────────────────────────────────
    "S192650101":  "Information Sciences",
    "S414566":     "Pattern Recognition",
    "S38677346":   "Evolutionary Computation",
    "S3035462843": "Complex and Intelligent Systems",
    # ── ML / AI journals with strong CI overlap ───────────────────────────
    "S196139623":  "Artificial Intelligence",
    "S62148650":   "Machine Learning",
    "S118988714":  "Journal of Machine Learning Research",
    "S121920818":  "Data Mining and Knowledge Discovery",
}

out = {}
print(f"Fetching metadata for {len(VENUES)} sources …\n")
for sid, key in VENUES.items():
    try:
        s = fetch(sid)
        out[key] = {
            "id": s["id"],
            "display_name": s.get("display_name", key),
            "issn_l": s.get("issn_l"),
            "works_count": s.get("works_count"),
        }
        print(f"  ✓  {key:<68}  n={s.get('works_count'):>6}")
    except Exception as e:
        print(f"  ✗  {key}  → {e}")
    time.sleep(0.12)

# Also search for a few journals where we only have a query, no pre-known ID
SEARCH_EXTRA = [
    'Journal of Optimization Theory and Applications',
    'Computational Optimization and Applications',
    'International Journal of Intelligent Systems',
    'Pattern Recognition Letters',
]
print("\nSearching for additional venues …\n")
for q in SEARCH_EXTRA:
    r = requests.get('https://api.openalex.org/sources',
        params={'search': q, 'per-page': 1, 'mailto': os.environ.get('OPENALEX_MAILTO', '')}, timeout=30)
    r.raise_for_status()
    hits = r.json().get('results', [])
    if hits:
        s = hits[0]
        name = s.get('display_name', q)
        if name not in out:
            out[name] = {
                "id": s["id"],
                "display_name": name,
                "issn_l": s.get("issn_l"),
                "works_count": s.get("works_count"),
            }
            print(f"  ✓  {name:<68}  n={s.get('works_count'):>6}")
        else:
            print(f"  ·  {name} (already in list)")
    else:
        print(f"  ✗  Nothing found for: {q}")
    time.sleep(0.12)

dest = HERE / "venues_v3.json"
# Always write _meta first so the scope header survives re-runs.
out_with_meta = {
    "_meta": {
        "name": "Computational Intelligence",
        "scope": "computational intelligence",
        "description": "Journals covering evolutionary computation, fuzzy systems, neural networks, swarm intelligence, soft computing, and related CI fields",
        "version": "v3",
    },
    **out,
}
dest.write_text(json.dumps(out_with_meta, indent=2, ensure_ascii=False) + "\n")
print(f"\nWrote {len(out)} venues → {dest}")

