"""Targeted name-based searches for specific CI journals."""
import json, time, urllib.request, urllib.parse

MAILTO = "j.m.cruzduarte@ieee.org"
BASE = "https://api.openalex.org/sources"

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

def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": f"mailto:{MAILTO}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())

EXACT_NAMES = [
    "Information Fusion",
    "Cognitive Computation",
    "International Journal of Fuzzy Systems",
    "Journal of Intelligent and Fuzzy Systems",
    "ACM Transactions on Intelligent Systems and Technology",
    "Granular Computing",
    "International Journal of Neural Systems",
    "Artificial Intelligence in Medicine",
    "Cognitive Systems Research",
    "Journal of Intelligent Information Systems",
    "Knowledge and Information Systems",
    "International Journal of Uncertainty Fuzziness and Knowledge-Based Systems",
    "IEEE Transactions on Human-Machine Systems",
    "ACM Transactions on Evolutionary Learning and Optimization",
    "International Journal of Swarm Intelligence Research",
    "Computers and Operations Research",
    "European Journal of Operational Research",
    "Annals of Operations Research",
    "Optimization Methods and Software",
    "IEEE Computational Intelligence Magazine",
    "Big Data and Cognitive Computing",
    "Computational Intelligence",
    "Computational Intelligence and Neuroscience",
    "Fuzzy Optimization and Decision Making",
    "Journal of Advanced Computational Intelligence and Intelligent Informatics",
]

print(f"Searching {len(EXACT_NAMES)} journal names...\n")
found = {}
for name in EXACT_NAMES:
    enc = urllib.parse.quote(name)
    url = f"{BASE}?search={enc}&filter=type:journal&per-page=5&sort=works_count:desc&select=id,display_name,works_count,type"
    try:
        data = fetch(url)
        time.sleep(0.15)
        results = data.get("results", [])
        if results:
            best = results[0]
            sid = best["id"].replace("https://openalex.org/", "")
            if sid in EXISTING:
                print(f"  SKIP (existing)  {best['display_name']}")
                continue
            print(f"  FOUND  {sid}  {best['display_name']}  works={best.get('works_count',0)}")
            found[best["display_name"]] = {"id": best["id"], "works": best.get("works_count", 0)}
        else:
            print(f"  NOT FOUND: {name}")
    except Exception as e:
        print(f"  ERR {name}: {e}")

print(f"\n=== Summary: {len(found)} new journals ===")
for jname, meta in sorted(found.items(), key=lambda x: -x[1]["works"]):
    sid = meta["id"].replace("https://openalex.org/", "")
    print(f'  {sid}  works={meta["works"]:5d}  "{jname}"')

