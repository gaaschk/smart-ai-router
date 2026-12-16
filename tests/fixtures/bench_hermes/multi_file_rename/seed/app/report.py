from app.source import fetch_data


def ok_count():
    return sum(1 for r in fetch_data() if r["ok"])
