"""List provinces that discovery has actually produced accounts for."""
import pathlib, sqlite3

DB = pathlib.Path(__file__).resolve().parents[1] / "data/database/research.db"
if DB.is_file():
    conn = sqlite3.connect(DB)
    for (prov,) in conn.execute(
        "SELECT DISTINCT province FROM instagram_accounts ORDER BY province"
    ):
        if prov:
            print(prov)
