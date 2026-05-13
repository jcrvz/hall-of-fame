"""Quick OpenAlex search for additional CI journals not yet in venues_v3.json."""
import json, time, urllib.request, urllib.parse

MAILTO = "j.m.cruzduarte@ieee.org"

EXISTING = {
    "S74726891","S140556538","S196139623","S122814990","S3035462843",
    "S39243548","S4210188800","S121920818","S900972176","S38677346",
    "S182392644","S13144211","S169411308","S47930974","S104797584",
    "S104780363","S4210169448","S2488537894","S4210191041","S4210210251",
    "S93787993","S134177497","S42080949","S4210175523","S4210209078",
    "S192650101","S33368595","S190680769","S57950554","S2764999920",
    "S139930977","S115925768","S111418578","S118988714","S52430896",
    "S10169007","S62148650","S125629831","S149828480","S147897268",
    "S123019304","S140962798","S45693802","S12647387","S414566",
    "S151820558","S65753830","S120411249","S2764346689",
}

CANDIDATE_IDS = [
    # Fuzzy & Decision
    ("S2735020552", "International Journal of Fuzzy Systems"),
    ("S2765434076", "Fuzzy Optimization and Decision Making"),
    ("S2778083843", "Granular Computing"),
    ("S153718931",  "International Journal of Uncertainty, Fuzziness and Knowledge-Based Systems"),
    ("S127572145",  "Journal of Intelligent and Fuzzy Systems"),
    # Cognitive/Neural
    ("S93490474",   "Cognitive Computation"),
    ("S42813895",   "International Journal of Neural Systems"),
    # Fusion / hybrid AI
    ("S156267251",  "Information Fusion"),
    # AI & tech
    ("S2737284767", "ACM Transactions on Intelligent Systems and Technology"),
    ("S2980949428", "ACM Transactions on Evolutionary Learning and Optimization"),
    # Biomedical CI
    ("S47679939",   "Artificial Intelligence in Medicine"),
    # Knowledge / agents
    ("S105246832",  "Journal of Intelligent Information Systems"),
    ("S2735434754", "Cognitive Systems Research"),
    # Emerging
    ("S4210196083", "IEEE Transactions on Emerging Topics in Computing"),
    ("S2738279394", "IEEE Transactions on Artificial Intelligence"),   # alt id?
    # Operations research / optimisation
    ("S184716831",  "Computers & Operations Research"),
    ("S153494295",  "European Journal of Operational Research"),
    # Metaheuristics
    ("S42895499",   "Annals of Operations Research"),
    ("S55000491",   "Optimization Methods and Software"),
]

SEARCH_QUERIES = [
    "computational intelligence",
    "evolutionary computation fuzzy systems",
    "swarm intelligence optimization",
    "neural networks deep learning",
    "metaheuristics",
    "granular computing",
    "fuzzy decision making",
    "cognitive computing",
    "information fusion intelligence",
]

BASE = "https://api.openalex.org/sources"

def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": f"mailto:{MAILTO}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())

found = {}

# 1. Check known candidate IDs directly
print("=== Checking candidate IDs ===")
for sid, name in CANDIDATE_IDS:
    if sid in EXISTING:
        continue
    try:
        data = fetch(f"{BASE}/{sid}?select=id,display_name,type,works_count,cited_by_count")
        time.sleep(0.12)
        if data.get("type") in ("journal", "repository"):
            raw_id = data["id"].replace("https://openalex.org/", "")
            print(f"  FOUND  {raw_id}  {data['display_name']}  works={data.get('works_count',0)}")
            found[data["display_name"]] = {"id": data["id"]}
    except Exception as e:
        print(f"  ERR {sid} {name}: {e}")

# 2. Search queries for discovery
print("\n=== Search queries ===")
for q in SEARCH_QUERIES:
    enc = urllib.parse.quote(q)
    url = f"{BASE}?search={enc}&filter=type:journal&per-page=10&sort=works_count:desc&select=id,display_name,works_count,cited_by_count"
    try:
        data = fetch(url)
        time.sleep(0.15)
        for s in data.get("results", []):
            sid = s["id"].replace("https://openalex.org/", "")
            if sid in EXISTING:
                continue
            if s.get("works_count", 0) < 500:
                continue
            display = s["display_name"]
            print(f"  {sid}  {display}  works={s.get('works_count',0)}")
            found[display] = {"id": s["id"]}
    except Exception as e:
        print(f"  ERR search '{q}': {e}")

print(f"\n=== {len(found)} new candidates total ===")
for name, meta in sorted(found.items()):
    sid = meta["id"].replace("https://openalex.org/", "")
    print(f'  "{name}": {{"id": "{meta["id"]}"}}')

