import json
from pathlib import Path

data = json.loads(Path(__file__).with_name("evidence.json").read_bytes())
assert len(data["attempts"]) == 42 and data["summary"]["verified"] == 37
for version, expected in [("3c8b", "fail"), ("e316", "pass")]:
    rows = [c for c in data["chart"] if c["attempt"] == version]
    assert len(rows) == 9
    assert {(c["second"], c["value"]) for c in rows} == {
        (t, n) for t in (15, 17, 19) for n in (43000, 30000, 5300)
    }
    for c in rows:
        assert c["verdict"] == expected, c
        left, right = c["span"]
        assert abs(right-left-293*c["value"]/50000) <= 4
        assert abs(left-(33 if expected=="fail" else 159)) <= 4
print("PASS: historical failure detected and revised chart accepted")
