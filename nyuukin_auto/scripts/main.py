#!/usr/bin/env python3
"""nyuukin-auto: Shopify Payments + Komoju 入金明細 週次 自動取得
発火: 毎週金曜 10:00 JST (GHA cron・cron-job.org)
格納:
  - Dropbox `⚫︎入金/{入金年JST}/{月}/Shopify_YYYY-MM-DD.csv` + `KOMOJU_YYYY-MM-DD.csv`
  - Google Drive `H683800_株式会社Japan Made屋/入金/{入金年JST}/{月}/` 同上

年月は決済会社の振込日(日本時間)。ファイル名・CSV内容は従来通り。既存年月を横断照合して重複を防ぐ。
"""
import argparse, urllib.request, urllib.parse, json, os, base64, csv, io, re, sys, tempfile, hashlib
from datetime import datetime, date, timezone, timedelta
from pathlib import Path

# ---- 環境変数 ----
SHOPIFY_STORE = os.environ.get("SHOPIFY_STORE", "9a6736-3.myshopify.com")
SHOPIFY_CLIENT_ID = os.environ["SHOPIFY_CLIENT_ID"]
SHOPIFY_CLIENT_SECRET = os.environ["SHOPIFY_CLIENT_SECRET"]
KOMOJU_SECRET_KEY = os.environ["KOMOJU_SECRET_KEY"]
DROPBOX_APP_KEY = os.environ["DROPBOX_APP_KEY"]
DROPBOX_APP_SECRET = os.environ["DROPBOX_APP_SECRET"]
DROPBOX_REFRESH_TOKEN = os.environ["DROPBOX_REFRESH_TOKEN"]
GOOGLE_DRIVE_TOKEN_JSON = os.environ["GOOGLE_DRIVE_TOKEN_JSON"]
CHATWORK_API_TOKEN = os.environ.get("CHATWORK_API_TOKEN", "")

# Drive
DRIVE_SHARED_DRIVE_ID = "0AEoD1iWSGDYGUk9PVA"
DRIVE_NYUUKIN_FOLDER_ID = "1S5XR3Rg1Ae1omEG0_CiAjaTKD_HIeXT-"  # 「入金」

# Dropbox
DROPBOX_NYUUKIN_ROOT = "/たくぞー/契約書/⚫︎入金"

# 通知
CHATWORK_MYCHAT = 218962687      # 失敗時
CHATWORK_HARA_DM = 444350966     # 成功時 (原様 DM・村上事務所)

# ---- Dropbox helper ----
_dropbox_token_cache = None
def dropbox_token():
    global _dropbox_token_cache
    if _dropbox_token_cache:
        return _dropbox_token_cache
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": DROPBOX_REFRESH_TOKEN,
    }).encode()
    auth = base64.b64encode(f"{DROPBOX_APP_KEY}:{DROPBOX_APP_SECRET}".encode()).decode()
    req = urllib.request.Request(
        "https://api.dropboxapi.com/oauth2/token",
        data=body,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"}
    )
    _dropbox_token_cache = json.loads(urllib.request.urlopen(req, timeout=30).read())["access_token"]
    return _dropbox_token_cache

def dropbox_exists(path):
    req = urllib.request.Request(
        "https://api.dropboxapi.com/2/files/get_metadata",
        data=json.dumps({"path": path}).encode(),
        headers={"Authorization": f"Bearer {dropbox_token()}", "Content-Type": "application/json"}
    )
    try:
        urllib.request.urlopen(req, timeout=30).read()
        return True
    except urllib.error.HTTPError as e:
        if e.code == 409: return False
        raise

def dropbox_upload(path, content_bytes):
    req = urllib.request.Request(
        "https://content.dropboxapi.com/2/files/upload",
        data=content_bytes,
        headers={
            "Authorization": f"Bearer {dropbox_token()}",
            "Content-Type": "application/octet-stream",
            "Dropbox-API-Arg": json.dumps({"path": path, "mode": "add", "autorename": False, "mute": True})
        }
    )
    return json.loads(urllib.request.urlopen(req, timeout=60).read())

# ---- Drive helper ----
_drive_service = None
def drive_service():
    global _drive_service
    if _drive_service: return _drive_service
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
        f.write(GOOGLE_DRIVE_TOKEN_JSON)
        token_path = f.name
    creds = Credentials.from_authorized_user_file(token_path)
    _drive_service = build("drive", "v3", credentials=creds)
    return _drive_service

def drive_get_or_create_folder(name, parent_id):
    """親配下から name 検索・存在すれば ID 返す・なければ作成"""
    q = f"'{parent_id}' in parents and name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    r = drive_service().files().list(q=q, supportsAllDrives=True, includeItemsFromAllDrives=True, fields="files(id,name)").execute()
    if r.get('files'):
        return r['files'][0]['id']
    body = {"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]}
    r = drive_service().files().create(body=body, supportsAllDrives=True, fields="id").execute()
    return r['id']

def drive_upload_bytes(filename, content_bytes, parent_id):
    """既存ファイル名あれば skip・なければ upload"""
    q = f"'{parent_id}' in parents and name='{filename}' and trashed=false"
    r = drive_service().files().list(q=q, supportsAllDrives=True, includeItemsFromAllDrives=True, fields="files(id,name)").execute()
    if r.get('files'):
        return {"skipped": True, "existing_id": r['files'][0]['id']}
    from googleapiclient.http import MediaIoBaseUpload
    media = MediaIoBaseUpload(io.BytesIO(content_bytes), mimetype="text/csv", resumable=False)
    r = drive_service().files().create(
        body={"name": filename, "parents": [parent_id]},
        media_body=media, supportsAllDrives=True, fields="id,name,size"
    ).execute()
    return {"skipped": False, "id": r['id']}

# ---- Shopify Payments ----
_shopify_token_cache = None
def shopify_token():
    global _shopify_token_cache
    if _shopify_token_cache: return _shopify_token_cache
    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": SHOPIFY_CLIENT_ID,
        "client_secret": SHOPIFY_CLIENT_SECRET
    }).encode()
    req = urllib.request.Request(
        f"https://{SHOPIFY_STORE}/admin/oauth/access_token",
        data=body,
        headers={"Accept": "application/json"}
    )
    _shopify_token_cache = json.loads(urllib.request.urlopen(req, timeout=30).read())["access_token"]
    return _shopify_token_cache

def shopify_gql(query):
    req = urllib.request.Request(
        f"https://{SHOPIFY_STORE}/admin/api/2026-01/graphql.json",
        data=json.dumps({"query": query}).encode(),
        headers={"X-Shopify-Access-Token": shopify_token(), "Content-Type": "application/json"}
    )
    return json.loads(urllib.request.urlopen(req, timeout=60).read())

def fetch_shopify_payouts(days_lookback=14):
    """直近 N 日以内の PAID payouts 取得"""
    q = '''{
      shopifyPaymentsAccount {
        payouts(first: 10, reverse: true) {
          edges {
            node {
              id
              legacyResourceId
              issuedAt
              status
              net { amount currencyCode }
            }
          }
        }
      }
    }'''
    r = shopify_gql(q)
    payouts = [e['node'] for e in r['data']['shopifyPaymentsAccount']['payouts']['edges']]
    # 過去 N 日以内 + PAID or IN_TRANSIT 系
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_lookback)
    filtered = []
    for p in payouts:
        issued = datetime.fromisoformat(p['issuedAt'].replace('Z', '+00:00'))
        if issued >= cutoff:
            filtered.append(p)
    return filtered

def fetch_recent_balance_transactions(days_lookback):
    """直近 N 日の全 balanceTransactions 取得 (associatedPayout で group する用)
    ⚠ query="payout_id:XXX" filter は効かない (全期間返る) ため lookback で早期 break
    """
    all_tx = []
    cursor = None
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_lookback)
    while True:
        after = f', after: "{cursor}"' if cursor else ''
        q = f'''{{
          shopifyPaymentsAccount {{
            balanceTransactions(first: 250, reverse: true{after}) {{
              pageInfo {{ hasNextPage endCursor }}
              edges {{
                cursor
                node {{
                  id
                  type
                  transactionDate
                  amount {{ amount currencyCode }}
                  fee {{ amount }}
                  net {{ amount }}
                  sourceType
                  sourceId
                  sourceOrderTransactionId
                  associatedOrder {{ id }}
                  associatedPayout {{ id status }}
                }}
              }}
            }}
          }}
        }}'''
        r = shopify_gql(q)
        conn = r['data']['shopifyPaymentsAccount']['balanceTransactions']
        older_found = False
        for e in conn['edges']:
            n = e['node']
            tdate = datetime.fromisoformat(n['transactionDate'].replace('Z', '+00:00'))
            if tdate < cutoff:
                older_found = True
                continue
            all_tx.append(n)
        if older_found or not conn['pageInfo']['hasNextPage']: break
        cursor = conn['pageInfo']['endCursor']
    return all_tx

def group_transactions_by_payout(all_tx):
    """associatedPayout.id → transactions list"""
    grouped = {}
    for tx in all_tx:
        ap = tx.get('associatedPayout') or {}
        aid = ap.get('id')
        if not aid: continue
        pid = aid.split('/')[-1]
        grouped.setdefault(pid, []).append(tx)
    return grouped

def build_shopify_csv(payout, transactions):
    """CSV 生成 (日付+金額+手数料の要件充足)"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "Transaction Date", "Type", "Order ID", "Amount", "Fee", "Net", "Currency",
        "Payout Date", "Payout ID", "Payout Status", "Payout Net"
    ])
    for tx in transactions:
        order_id = tx.get('associatedOrder', {}).get('id', '') if tx.get('associatedOrder') else ''
        # gid://shopify/Order/1234567890 → 1234567890
        order_num = order_id.split('/')[-1] if order_id else ''
        w.writerow([
            tx['transactionDate'],
            tx['type'],
            order_num,
            tx['amount']['amount'],
            tx.get('fee', {}).get('amount', '0'),
            tx.get('net', {}).get('amount', '0'),
            tx['amount']['currencyCode'],
            payout['issuedAt'],
            payout['legacyResourceId'],
            payout['status'],
            payout['net']['amount'],
        ])
    return buf.getvalue().encode('utf-8')

# ---- Komoju ----
def komoju_get(path):
    auth = base64.b64encode(f"{KOMOJU_SECRET_KEY}:".encode()).decode()
    req = urllib.request.Request(
        f"https://komoju.com{path}",
        headers={"Authorization": f"Basic {auth}"}
    )
    return json.loads(urllib.request.urlopen(req, timeout=30).read())

def fetch_komoju_settlements(days_lookback=14):
    """直近 N 日以内の settlements 取得"""
    all_sett = []
    for page in range(1, 20):
        data = komoju_get(f"/api/v1/settlements?per_page=50&page={page}")
        all_sett.extend(data.get('data', []))
        if page >= data.get('last_page', 1): break
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_lookback)
    return [s for s in all_sett if datetime.fromisoformat(s['cutoff_time'].replace('Z','+00:00')) >= cutoff]

def download_komoju_csv(settlement):
    """settlement.download.csv URL から S3 経由で DL"""
    url = settlement['download']['csv']
    return urllib.request.urlopen(url, timeout=60).read()

# ---- 格納 ----
def month_folder_from_date(date_str):
    """'2026-09-04' → '09'"""
    dt = datetime.fromisoformat(date_str.replace('Z','+00:00'))
    return f"{dt.month:02d}"

def year_folder_from_date(date_str):
    dt = datetime.fromisoformat(date_str.replace('Z','+00:00'))
    return str(dt.year)

def date_only(date_str):
    """'2026-09-04T00:00:00Z' → '2026-09-04'"""
    return date_str.split('T')[0]

def ensure_drive_month_folder(year, month):
    """入金/{year}/{month}/ を確保して folder_id 返す"""
    year_id = drive_get_or_create_folder(year, DRIVE_NYUUKIN_FOLDER_ID)
    return drive_get_or_create_folder(month, year_id)

JST = timezone(timedelta(hours=9))

def shopify_transfer_day(payout):
    """Provider-reported payout issue date, not the bank-credit confirmation."""
    try:
        issued = datetime.fromisoformat(payout["issuedAt"].replace("Z", "+00:00"))
        if issued.tzinfo is None:
            raise ValueError
        return issued.astimezone(JST).date()
    except (KeyError, ValueError, TypeError, AttributeError):
        raise RuntimeError("Shopifyの入金日を確認できません") from None

def komoju_transfer_day(content):
    """Use the settlement CSV bank_transfer_amount row's Transfer Date.
    Other transfer-date rows must agree. Blank dates only on known summary/fee rows.
    """
    try:
        rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True))
        header = rows[0]
        if header.count("Type") != 1 or header.count("Transfer Date") != 1:
            raise ValueError
        ii, di = header.index("Type"), header.index("Transfer Date")
        transfer = []
        dates = set()
        for row in rows[1:]:
            if not row or not any(x.strip() for x in row):
                continue
            if len(row) != len(header):
                raise ValueError
            typ, val = row[ii].strip(), row[di].strip()
            if not val:
                if typ not in ("settlement_total", "bank_transfer_fee"):
                    raise ValueError
                continue
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
                raise ValueError
            day = date.fromisoformat(val)
            dates.add(day)
            if typ == "bank_transfer_amount":
                transfer.append(day)
        if len(transfer) != 1 or dates != {transfer[0]}:
            raise ValueError
        return transfer[0]
    except (IndexError, ValueError, UnicodeError, csv.Error, TypeError, AttributeError):
        raise RuntimeError("KOMOJU CSVの振込日を一意確認できません") from None

def placement_months(date_str, acquired_at, transfer_day):
    """Legacy business month, actual payout month, and acquisition month.
    Search all intervening months to prevent duplicates across prior placements.
    """
    if acquired_at.tzinfo is None or type(transfer_day) is not date:
        raise RuntimeError("取得時刻または入金日不明")
    acquired = acquired_at.astimezone(JST)
    legacy = int(year_folder_from_date(date_str)), int(month_folder_from_date(date_str))
    points = [legacy, (acquired.year, acquired.month), (transfer_day.year, transfer_day.month)]
    first, last = min(points), max(points)
    if (last[0] - first[0]) * 12 + last[1] - first[1] > 120:
        raise RuntimeError("照合期間が過大")
    result = []
    y, m = first
    while (y, m) <= last:
        result.append(f"{y:04d}/{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return result

def dropbox_file_metadata(path):
    req = urllib.request.Request(
        "https://api.dropboxapi.com/2/files/get_metadata",
        data=json.dumps({"path": path}).encode(),
        headers={"Authorization": f"Bearer {dropbox_token()}", "Content-Type": "application/json"})
    try:
        data = json.loads(urllib.request.urlopen(req, timeout=30).read())
    except urllib.error.HTTPError as e:
        if e.code == 409:
            try:
                err = json.loads(e.read())["error"]
                if err[".tag"] == "path" and err["path"][".tag"] == "not_found":
                    return None
            except (KeyError, ValueError, TypeError):
                pass
        raise RuntimeError("Dropboxメタデータ未確認") from None
    if data.get(".tag") != "file" or not data.get("content_hash"):
        raise RuntimeError("Dropboxファイル証拠不足")
    return data

def drive_exact_child(parent, name, folder=False):
    # Inputs are fixed numeric folders or known, date-based filenames.
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise RuntimeError("Drive名前不正")
    q = f"'{parent}' in parents and name='{name}' and trashed=false"
    fields = "nextPageToken,incompleteSearch,files(id,name,mimeType,md5Checksum,size)"
    token = None
    found = []
    seen = set()
    while True:
        kwargs = dict(q=q, supportsAllDrives=True, includeItemsFromAllDrives=True,
                      corpora="drive", driveId=DRIVE_SHARED_DRIVE_ID, fields=fields, pageSize=100)
        if token:
            kwargs["pageToken"] = token
        r = drive_service().files().list(**kwargs).execute()
        if r.get("incompleteSearch") or not isinstance(r.get("files"), list):
            raise RuntimeError("Drive照合不完全")
        found.extend(r["files"])
        token = r.get("nextPageToken")
        if not token:
            break
        if token in seen:
            raise RuntimeError("Driveページ重複")
        seen.add(token)
    if len(found) > 1:
        raise RuntimeError("Drive同名複数、既存格納を保留")
    if not found:
        return None
    item = found[0]
    if not item.get("id") or item.get("name") != name:
        raise RuntimeError("Drive照合不一致")
    if (item.get("mimeType") == "application/vnd.google-apps.folder") != folder:
        raise RuntimeError("Drive種類不一致")
    if not folder and not item.get("md5Checksum"):
        raise RuntimeError("Driveファイル証拠不足")
    return item

def drive_month_existing(month):
    year, mm = month.split("/")
    y = drive_exact_child(DRIVE_NYUUKIN_FOLDER_ID, year, folder=True)
    if not y:
        return None
    m = drive_exact_child(y["id"], mm, folder=True)
    return m["id"] if m else None

def db_hash(content):
    block = 4 * 1024 * 1024
    return hashlib.sha256(b"".join(hashlib.sha256(content[i:i+block]).digest()
                                  for i in range(0, len(content), block))).hexdigest()

def lookup_placements(date_str, filename, acquired_at, transfer_day):
    result = {}
    for month in placement_months(date_str, acquired_at, transfer_day):
        db = dropbox_file_metadata(f"{DROPBOX_NYUUKIN_ROOT}/{month}/{filename}")
        folder = drive_month_existing(month)
        dr = drive_exact_child(folder, filename) if folder else None
        if db or dr:
            result[month] = (db, dr)
    return result

def choose_placement(found, transfer_day, content):
    if len(found) > 1:
        raise RuntimeError("同名CSVの格納月が複数、重複防止のため保留")
    if not found:
        return transfer_day.strftime("%Y/%m"), None, None
    month, (db, dr) = next(iter(found.items()))
    if db and db.get("content_hash") != db_hash(content):
        raise RuntimeError("Dropboxの既存CSVと取得内容が異なるため保留")
    if dr and dr.get("md5Checksum") != hashlib.md5(content).hexdigest():
        raise RuntimeError("Driveの既存CSVと取得内容が異なるため保留")
    if month != transfer_day.strftime("%Y/%m") and not (db and dr):
        raise RuntimeError("旧誤月に片側のみ存在、重複回避のため保留")
    return month, db, dr

def store_file(source_name, date_str, filename, content_bytes, *, transfer_day, dry_run=False, acquired_at=None):
    """新規は入金月、既存両側一致は保持。旧誤月片側補完は保留。"""
    acquired_at = acquired_at if acquired_at is not None else datetime.now(JST)
    if acquired_at.tzinfo is None or type(transfer_day) is not date:
        raise RuntimeError("取得時刻または入金日不明")
    if dry_run:
        month = transfer_day.strftime("%Y/%m")
        print(f"  [{source_name}] {filename} → {month} (dry-run: 書き込みなし・既存照合未実施)")
        return {"dropbox": "dry-run", "drive": "dry-run", "month": month}
    month, db, dr = choose_placement(lookup_placements(date_str, filename, acquired_at, transfer_day),
                                     transfer_day, content_bytes)
    year, mm = month.split("/")
    path = f"{DROPBOX_NYUUKIN_ROOT}/{month}/{filename}"
    print(f"  [{source_name}] {filename} → {month}")
    # Dropbox add/autorename false; unknown effects fail and reconcile next run.
    drop_r = {"skipped": True} if db else dropbox_upload(path, content_bytes)
    fresh_db = dropbox_file_metadata(path)
    if not fresh_db or fresh_db.get("content_hash") != db_hash(content_bytes):
        raise RuntimeError("Dropbox保存結果未確認")
    drive_month_id = drive_month_existing(month)
    if not drive_month_id:
        drive_month_id = ensure_drive_month_folder(year, mm)
    fresh_dr = drive_exact_child(drive_month_id, filename)
    if fresh_dr and fresh_dr.get("md5Checksum") != hashlib.md5(content_bytes).hexdigest():
        raise RuntimeError("Drive既存CSVと取得内容が異なるため保留")
    drive_r = {"skipped": True} if fresh_dr else drive_upload_bytes(filename, content_bytes, drive_month_id)
    final = lookup_placements(date_str, filename, acquired_at, transfer_day)
    final_month, db, dr = choose_placement(final, transfer_day, content_bytes)
    if final_month != month or not db or not dr:
        raise RuntimeError("Dropbox/Drive一致の保存結果未確認")
    return {"dropbox": drop_r, "drive": drive_r, "month": month}

# ---- Chatwork ----
def notify_chatwork(room_id, body):
    if not CHATWORK_API_TOKEN: return
    data = urllib.parse.urlencode({"body": body, "self_unread": 1}).encode()
    req = urllib.request.Request(
        f"https://api.chatwork.com/v2/rooms/{room_id}/messages",
        data=data,
        headers={"X-ChatWorkToken": CHATWORK_API_TOKEN, "Content-Type": "application/x-www-form-urlencoded"}
    )
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print(f"[Chatwork通知失敗 rid={room_id}] {e}", file=sys.stderr)

# ---- Main ----
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--source', choices=['shopify', 'komoju', 'both'], default='both')
    ap.add_argument('--days-lookback', type=int, default=14, help='何日以内の payout/settlement を対象にするか')
    ap.add_argument('--no-notify', action='store_true', help='原様DM/マイチャット通知を抑制 (補完実行時など)')
    args = ap.parse_args()

    print(f"=== nyuukin-auto 発火 ({datetime.now(timezone(timedelta(hours=9))).isoformat()}) ===")
    print(f"source={args.source} / dry_run={args.dry_run} / lookback={args.days_lookback}日 / no_notify={args.no_notify}")

    results = {"shopify": [], "komoju": [], "errors": []}

    # Shopify
    if args.source in ('shopify', 'both'):
        try:
            print("\n### Shopify Payments ###")
            payouts = fetch_shopify_payouts(days_lookback=args.days_lookback)
            print(f"対象 payouts: {len(payouts)}件")
            # 直近 balanceTransactions 一括取得 → payout ごとに group
            all_tx = fetch_recent_balance_transactions(days_lookback=args.days_lookback + 7)  # payout に含まれる古い tx も拾う
            grouped = group_transactions_by_payout(all_tx)
            print(f"直近 balanceTransactions: {len(all_tx)}件 / {len(grouped)} payouts に group")
            for p in payouts:
                pd = date_only(p['issuedAt'])
                filename = f"Shopify_{pd}.csv"
                transactions = grouped.get(p['legacyResourceId'], [])
                from collections import Counter
                type_counts = Counter(t['type'] for t in transactions)
                print(f"    Payout {pd} type内訳: {dict(type_counts)}  total={len(transactions)}")
                csv_bytes = build_shopify_csv(p, transactions)
                r = store_file("Shopify", p['issuedAt'], filename, csv_bytes, transfer_day=shopify_transfer_day(p), dry_run=args.dry_run)
                uploaded = (not args.dry_run) and (
                    (isinstance(r.get("dropbox"), dict) and not r["dropbox"].get("skipped", False)) or
                    (isinstance(r.get("drive"), dict) and not r["drive"].get("skipped", False))
                )
                results["shopify"].append({"file": filename, "tx_count": len(transactions), "amount": p['net']['amount'], "uploaded": uploaded, "month": r["month"]})
        except Exception as e:
            print(f"❌ Shopify エラー: {e}", file=sys.stderr)
            results["errors"].append(f"Shopify: {e}")

    # Komoju
    if args.source in ('komoju', 'both'):
        try:
            print("\n### Komoju Settlements ###")
            settlements = fetch_komoju_settlements(days_lookback=args.days_lookback)
            print(f"対象 settlements: {len(settlements)}件")
            for s in settlements:
                pd = date_only(s['cutoff_time'])
                filename = f"KOMOJU_{pd}.csv"
                csv_bytes = download_komoju_csv(s)
                r = store_file("Komoju", s['cutoff_time'], filename, csv_bytes, transfer_day=komoju_transfer_day(csv_bytes), dry_run=args.dry_run)
                uploaded = (not args.dry_run) and (
                    (isinstance(r.get("dropbox"), dict) and not r["dropbox"].get("skipped", False)) or
                    (isinstance(r.get("drive"), dict) and not r["drive"].get("skipped", False))
                )
                results["komoju"].append({"file": filename, "size": len(csv_bytes), "amount": s['transaction_amount_cents'], "uploaded": uploaded, "month": r["month"]})
        except Exception as e:
            print(f"❌ Komoju エラー: {e}", file=sys.stderr)
            results["errors"].append(f"Komoju: {e}")

    # 結果サマリ
    print(f"\n=== 完了 ===")
    print(f"Shopify: {len(results['shopify'])}件 / Komoju: {len(results['komoju'])}件 / エラー: {len(results['errors'])}件")

    # 通知
    if args.dry_run or args.no_notify:
        pass  # dry-run/no-notify 時は通知なし
    elif results['errors']:
        # 失敗時 → マイチャット
        notify_chatwork(CHATWORK_MYCHAT,
            f"[title]⚠ nyuukin-auto 失敗[/title]\n" + "\n".join(results['errors']) +
            "\n\n復旧手順: workflow_dispatch で再実行\nhttps://github.com/yamamototti23-sketch/takuzooo-dashboard/actions/workflows/nyuukin_auto.yml"
        )
    else:
        # 成功時: uploaded 済み CSV のみで判定 (全 skip = 冪等 skip 完了 → silent skip・§ 通知設計の第一原則 準拠)
        uploaded_shopify = [s for s in results['shopify'] if s.get('uploaded')]
        uploaded_komoju = [s for s in results['komoju'] if s.get('uploaded')]
        if uploaded_shopify or uploaded_komoju:
            # 新規格納あり → 原様 DM
            body = "[title]入金明細CSV 週次自動格納 完了[/title]\n"
            months = sorted({s["month"] for s in uploaded_shopify + uploaded_komoju})
            body += "Google共有ドライブ" + "・".join(f"「入金/{m}/」" for m in months) + "に格納しました。\n\n"
            if uploaded_shopify:
                body += f"・Shopify Payments: {len(uploaded_shopify)}件\n"
                for s in uploaded_shopify:
                    body += f"   ・{s['month']}/{s['file']} ({s['tx_count']}tx)\n"
            if uploaded_komoju:
                body += f"・Komoju: {len(uploaded_komoju)}件\n"
                for s in uploaded_komoju:
                    body += f"   ・{s['month']}/{s['file']}\n"
            body += "\nご確認よろしくお願いいたします。"
            notify_chatwork(CHATWORK_HARA_DM, body)
        else:
            print("[silent] 全 CSV 冪等 skip (uploaded=0件) → 原様通知抑制")

    return 1 if results['errors'] else 0

if __name__ == "__main__":
    sys.exit(main())
