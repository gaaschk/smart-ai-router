from app.source import load_records


def ok_count():
    return sum(1 for r in load_records() if r["ok"])
