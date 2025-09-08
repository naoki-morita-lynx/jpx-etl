import os, io, re, hashlib, datetime as dt
import pandas as pd
from supabase import create_client, Client

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_KEY"]   # service_role（必ずSecretsで管理）
BUCKET = os.environ.get("BUCKET","jpx")
PREFIX = os.environ.get("PREFIX","raw/2025/09")  # 例: raw/2025/09

ISSUE_RE = re.compile(r"OOP\s*([CP])\s*(\d{4})\s*[-–−－]\s*(\d{5})", re.I)

def get_client() -> Client:
    return create_client(SUPABASE_URL, SUPABASE_KEY)

def list_xlsx_paths(client: Client, prefix: str):
    paths = []
    page = 0
    while True:
        items = client.storage.from_(BUCKET).list(path=prefix, limit=1000, offset=page*1000)
        if not items: break
        for it in items:
            name = it.get("name")
            if name and name.lower().endswith(".xlsx"):
                paths.append(f"{prefix}/{name}" if not name.startswith(prefix) else name)
        page += 1
    return paths

def download_bytes(client: Client, path: str) -> bytes:
    return client.storage.from_(BUCKET).download(path)

def detect_header_row(df0):
    for i in range(min(30, len(df0))):
        row = " ".join(df0.iloc[i].astype(str).tolist())
        if ("分類 Product Class" in row) and ("Contract Issue" in row):
            return i
    return 0

def parse_one(content: bytes, filename: str) -> pd.DataFrame:
    m = re.search(r"(\d{8})", filename)
    trade_date = dt.datetime.strptime(m.group(1), "%Y%m%d").date() if m else None

    if "whole_day.xlsx" in filename and "J-NET" not in filename:
        session = "日中・立会"
    elif "whole_day_J-NET" in filename:
        session = "日中・J-NET"
    elif "night.xlsx" in filename and "J-NET" not in filename:
        session = "夜間・立会"
    else:
        session = "夜間・J-NET"

    file_hash = hashlib.md5(content).hexdigest()

    df0 = pd.read_excel(io.BytesIO(content), sheet_name="手口上位一覧", header=None)
    hdr = detect_header_row(df0)
    df  = pd.read_excel(io.BytesIO(content), sheet_name="手口上位一覧", header=hdr)

    df.columns = [str(c).replace("\n"," ").strip() for c in df.columns]
    vol_col = [c for c in df.columns if "Volume" in c or "取引高" in c][0]
    take = df[["分類 Product Class","Contract Issue","順位","参加者 Participant",vol_col]].dropna()
    take.columns = ["product_class","issue","rank","participant","volume"]

    take["rank"] = pd.to_numeric(take["rank"], errors="coerce")
    take["volume"] = pd.to_numeric(take["volume"], errors="coerce")
    take["participant"] = take["participant"].astype(str).str.extract(r"(\d{4,6})")
    take["participant"] = pd.to_numeric(take["participant"], errors="coerce")
    take = take.dropna(subset=["product_class","issue","rank","participant","volume"])
    take = take[take["product_class"].astype(str).str.contains("NK225E", na=False)]

    parsed = take["issue"].astype(str).str.extract(ISSUE_RE)
    parsed.columns = ["cp","yymm","strike"]
    parsed["strike"] = pd.to_numeric(parsed["strike"], errors="coerce")

    out = pd.concat([take.reset_index(drop=True), parsed], axis=1)
    out = out.dropna(subset=["cp","yymm","strike","volume","participant"])
    out = out[(out["strike"]>=30000) & (out["strike"]<=50000)]
    out["session"] = session
    out["trade_date"] = trade_date
    out["file_path"] = filename
    out["file_hash"] = file_hash
    return out

def upsert_rows(client: Client, df: pd.DataFrame) -> int:
    if df.empty: return 0
    cols = ["trade_date","session","product_class","cp","maturity_yymm","strike",
            "participant_code","rank","volume","file_path","file_hash"]
    recs = df.rename(columns={"yymm":"maturity_yymm","participant":"participant_code"})[cols].to_dict(orient="records")
    res = client.table("fct_option_flow").upsert(
        recs,
        on_conflict="trade_date,session,product_class,cp,maturity_yymm,strike,participant_code,rank,file_hash"
    ).execute()
    return len(recs)

def main():
    client = get_client()
    total = 0
    paths = list_xlsx_paths(client, PREFIX)
    if not paths:
        print(f"No files under {PREFIX}")
    for p in paths:
        try:
            bin = download_bytes(client, p)
            df = parse_one(bin, os.path.basename(p))
            total += upsert_rows(client, df)
            print(f"loaded {len(df)} rows from {p}")
        except Exception as e:
            print(f"ERROR {p}: {e}")
    print("inserted rows:", total)

if __name__ == "__main__":
    main()
