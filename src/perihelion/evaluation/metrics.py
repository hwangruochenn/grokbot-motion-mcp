from pathlib import Path

from ..runtime.experiments import DATA

DOCS = Path(DATA).parent


def metric(num, n, applicable):
    return {
        "numerator": num,
        "denominator": n,
        "applicable": applicable,
        "unknown": applicable - n,
        "value": num / n if n else None,
    }
