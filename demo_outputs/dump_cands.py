import json
p = r"E:\aphelion\perihelion\demo_outputs\rerun_search_raw.json"
d = json.load(open(p, encoding="utf-8"))
for name in ["hook", "pain", "pain_contrast", "selection", "composition", "summary"]:
    print("=" * 80)
    print(name)
    for i, c in enumerate(d[name]["candidates"], 1):
        print(f"\n#{i} {c['card_uid']}")
        print(" title:", c["title"])
        print(" intent:", c["intent"][:260].replace("\n", " "))
        print(" cue_chain:", c["cue_chain"])
        print(" materials:", c["materials"])
        print(
            " scores: final",
            c["final_score"],
            "semantic",
            c["semantic_score"],
            "bandit",
            c["bandit_theta"],
            "recency",
            c["recency_penalty"],
        )
        print(" duration:", c["duration"], "disambiguation:", c.get("disambiguation_note"))
        for a in c["actions"]:
            print(f"  action clip={a.get('clip_sec')} cue={a.get('cue')}")
