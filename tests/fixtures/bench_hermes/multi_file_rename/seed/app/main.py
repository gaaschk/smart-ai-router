from app import source
from app.report import ok_count


def main():
    print(f"{len(source.fetch_data())} records, {ok_count()} ok")


if __name__ == "__main__":
    main()
