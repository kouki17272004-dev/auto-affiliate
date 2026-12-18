#!/usr/bin/env python3
"""
auto_affiliate.py — Claude Code CLI (claude -p) 全自動アフィリエイトサイト生成・公開パイプライン
標準ライブラリのみで動作（pip install 不要 / Python 3.10+）。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"
CSV_PATH = ROOT / "products.csv"
DB_PATH = ROOT / "state.db"
SITE_DIR = ROOT / "site"
POSTS_DIR = SITE_DIR / "posts"
OUTBOX_DIR = ROOT / "outbox"
LOG_PATH = ROOT / "run.log"

RAKUTEN_SEARCH_URL = "https://openapi.rakuten.co.jp/ichibams/api/IchibaItem/Search/20260701"
DISALLOWED_PATTERNS = [
    r"<script\b",
    r"<iframe\b",
    r"<object\b",
    r"<embed\b",
    r"\bon\w+\s*=",
    r"javascript:",
]

CSV_FIELDS = [
    "id", "keyword", "product_name", "affiliate_url", "network",
    "price_note", "category", "specs_hint", "image_url", "enabled"
]


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def log(msg: str) -> None:
    line = f"[{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def notify_discord(text: str) -> None:
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not url:
        return
    payload = json.dumps({"content": text[:1900]}).encode("utf-8")
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except Exception as e:
        log(f"Discord通知失敗: {e}")


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS posts (
            slug TEXT PRIMARY KEY,
            product_id TEXT NOT NULL,
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            meta_description TEXT NOT NULL,
            affiliate_url TEXT NOT NULL,
            network TEXT NOT NULL,
            status TEXT NOT NULL,
            cost_usd REAL DEFAULT 0.0,
            published_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def ensure_csv() -> None:
    if CSV_PATH.exists():
        return
    with CSV_PATH.open("w", encoding="utf-8", newline="") as f:
        csv.DictWriter(f, fieldnames=CSV_FIELDS).writeheader()


def read_products() -> list[dict[str, str]]:
    ensure_csv()
    with CSV_PATH.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def append_products(new_rows: list[dict[str, str]]) -> int:
    if not new_rows:
        return 0
    existing = read_products()
    existing_ids = {r.get("id", "") for r in existing}
    existing_urls = {r.get("affiliate_url", "") for r in existing}
    added = 0
    with CSV_PATH.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        for row in new_rows:
            if row["id"] in existing_ids or row["affiliate_url"] in existing_urls:
                continue
            w.writerow({k: row.get(k, "") for k in CSV_FIELDS})
            existing_ids.add(row["id"])
            existing_urls.add(row["affiliate_url"])
            added += 1
    return added


def sync_rakuten_products() -> int:
    """楽天商品検索API (20260701版) で商品を自動補充。未設定ならスキップ。"""
    app_id = os.environ.get("RAKUTEN_APP_ID", "").strip()
    access_key = os.environ.get("RAKUTEN_ACCESS_KEY", "").strip()
    aff_id = os.environ.get("RAKUTEN_AFFILIATE_ID", "").strip()
    referer = os.environ.get("RAKUTEN_REFERER", "").strip()
    keywords_raw = os.environ.get("RAKUTEN_KEYWORDS", "").strip()

    if not (app_id and access_key and keywords_raw):
        log("楽天API設定が未入力のためスキップ（products.csv の商品を使用）")
        return 0

    total_added = 0
    for kw in [k.strip() for k in keywords_raw.split(",") if k.strip()]:
        params = {
            "applicationId": app_id,
            "accessKey": access_key,
            "keyword": kw,
            "formatVersion": "2",
            "hits": "5",
            "sort": "-reviewCount",
        }
        if aff_id:
            params["affiliateId"] = aff_id

        url = f"{RAKUTEN_SEARCH_URL}?{urllib.parse.urlencode(params)}"
        headers = {"User-Agent": "auto-affiliate-bot/1.0"}
        if referer:
            headers["Referer"] = referer
            headers["Origin"] = referer.rstrip("/")

        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            log(f"楽天API HTTPエラー ({kw}): {e.code} {e.reason}")
            notify_discord(f"[警告] 楽天APIエラー ({kw}): HTTP {e.code}")
            time.sleep(1.5)
            continue
        except Exception as e:
            log(f"楽天API通信エラー ({kw}): {e}")
            time.sleep(1.5)
            continue

        rows: list[dict[str, str]] = []
        for raw_item in data.get("Items", []):
            item = raw_item.get("Item", raw_item)
            item_code = str(item.get("itemCode", "")).strip()
            item_name = str(item.get("itemName", "")).strip()
            aff_url = str(item.get("affiliateUrl") or item.get("itemUrl") or "").strip()
            if not (item_code and item_name and aff_url):
                continue
            price = item.get("itemPrice")
            review_avg = item.get("reviewAverage")
            review_cnt = item.get("reviewCount")
            imgs = item.get("mediumImageUrls") or []
            img_url = ""
            if imgs:
                first = imgs[0]
                img_url = first.get("imageUrl", "") if isinstance(first, dict) else str(first)

            rows.append({
                "id": "rk_" + re.sub(r"[^a-zA-Z0-9_-]", "_", item_code)[:40],
                "keyword": kw,
                "product_name": item_name[:120],
                "affiliate_url": aff_url,
                "network": "rakuten",
                "price_note": f"取得時点目安: {price}円（最新価格はリンク先で確認）" if price else "最新価格はリンク先で確認",
                "category": kw,
                "specs_hint": f"レビュー平均: {review_avg} / 件数: {review_cnt}" if review_avg else "",
                "image_url": img_url,
                "enabled": "1",
            })
        total_added += append_products(rows)
        time.sleep(1.3)

    log(f"楽天API同期完了: {total_added} 件追加")
    return total_added


def pick_next_product(conn: sqlite3.Connection) -> dict[str, str] | None:
    done = {
        r[0]
        for r in conn.execute("SELECT product_id FROM posts WHERE status = 'published'").fetchall()
    }
    for row in read_products():
        if row.get("enabled", "1").strip() not in ("1", "true", "TRUE", "yes"):
            continue
        pid = row.get("id", "").strip()
        url = row.get("affiliate_url", "").strip()
        if not pid or not url.startswith(("https://", "http://")):
            continue
        if pid not in done:
            return row
    return None


def check_url_alive(url: str) -> bool:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; LinkChecker/1.0)"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status < 400
    except urllib.error.HTTPError as e:
        if e.code in (403, 405, 429):
            log(f"URL確認スキップ（bot制限の可能性 HTTP {e.code}）: {url}")
            return True
        log(f"URL確認失敗 (HTTP {e.code}): {url}")
        return False
    except Exception as e:
        log(f"URL確認エラー: {e}")
        return False


def build_prompt(product: dict[str, str]) -> str:
    return f"""
あなたは日本語の比較・選び方メディア編集者です。CLAUDE.mdの規約に従い、以下の商品を紹介する実用記事をJSON形式のみで出力してください。

【対象商品（事実情報・これ以外のURLや価格を捏造しない）】
- 商品ID: {product['id']}
- 検索意図キーワード: {product['keyword']}
- 商品名: {product['product_name']}
- ASP種別: {product['network']}
- 価格メモ: {product['price_note'] or '最新価格はリンク先で確認'}
- カテゴリ: {product['category'] or 'おすすめ'}
- 補足情報: {product['specs_hint'] or 'なし'}

【厳守ルール】
1. 出力は純粋なJSONオブジェクト1個のみ（前後の解説文・マークダウン装飾不要）。
2. アフィリエイトURLは絶対に自分で書かず、商品カードを入れたい箇所（最大2箇所）にそのまま `{{{{PRODUCT_CARD}}}}` という目印だけ置くこと。
3. 未確認の価格・割引率・在庫・医療効果・「絶対」「No.1」等の誇大表現は禁止。最新価格や在庫は「リンク先の公式ページで確認してください」と書くこと。
4. 自分が実際に購入・使用したかのような虚偽の体験談（「昨日届いた」「使ってみたら」等）は禁止。スペック・選び方の基準から客観的に解説すること。
5. 使用可能なHTMLタグは p, h2, h3, ul, ol, li, strong, em, br, table, thead, tbody, tr, th, td, blockquote のみ。script / style / a タグは禁止。
6. 本文は1500〜2500文字程度で、比較表（table）またはチェックリスト、向いている人・向いていない人、購入前の注意点を必ず含めること。

【JSONスキーマ】
{{
  "title": "SEOを意識した32〜48文字の日本語タイトル",
  "slug": "kebab-case-ascii-slug",
  "category": "カテゴリ名",
  "meta_description": "90〜130文字の要約",
  "hero_lead": "読者の悩みを言語化する冒頭リード（2〜3文）",
  "body_html": "<h2>...</h2><p>...</p>{{{{PRODUCT_CARD}}}}...",
  "faq": [
    {{"q": "よくある質問1", "a": "客観的な回答1"}},
    {{"q": "よくある質問2", "a": "客観的な回答2"}}
  ],
  "x_post_text": "X投稿用の紹介文（110文字以内・ハッシュタグ2個・#PR を含める）"
}}
""".strip()


def extract_json_object(raw: str) -> dict[str, Any]:
    raw = raw.strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, re.DOTALL)
    if m:
        raw = m.group(1)
    else:
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1 and end > start:
            raw = raw[start:end + 1]
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("JSONルートがオブジェクトではありません")
    return obj


def call_claude_cli(prompt: str) -> tuple[dict[str, Any], float]:
    claude_bin = shutil.which("claude")
    if not claude_bin:
        raise RuntimeError("`claude` コマンドが見つかりません。Claude Code CLIのインストールとPATHを確認してください。")

    use_web = os.environ.get("CLAUDE_ENABLE_WEB_RESEARCH", "0") == "1"
    max_turns = os.environ.get("CLAUDE_MAX_TURNS", "6")
    model = os.environ.get("CLAUDE_MODEL", "").strip()

    cmd = [
        claude_bin,
        "--output-format", "json",
        "--max-turns", max_turns,
        "--disallowedTools", "Bash,Edit,Write",
    ]
    if use_web:
        cmd += ["--allowedTools", "WebSearch,WebFetch"]
    if model:
        cmd += ["--model", model]
    cmd.append("-p")

    log(f"Claude Code実行開始 (web_research={use_web}, max_turns={max_turns})")
    proc = subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude終了コード {proc.returncode}: {proc.stderr[:500]}")

    cost = 0.0
    stdout = proc.stdout.strip()
    try:
        envelope = json.loads(stdout)
        if isinstance(envelope, dict) and "result" in envelope:
            if envelope.get("is_error"):
                raise RuntimeError(f"claudeエラー: {envelope.get('result')}")
            cost = float(envelope.get("total_cost_usd") or 0.0)
            inner_text = str(envelope["result"])
        else:
            inner_text = stdout
    except json.JSONDecodeError:
        inner_text = stdout

    return extract_json_object(inner_text), cost


def build_mock_article(product: dict[str, str]) -> dict[str, Any]:
    name = product["product_name"]
    slug = re.sub(r"[^a-z0-9]+", "-", product["id"].lower()).strip("-") or "sample-item"
    return {
        "title": f"{name}の選び方と注意点｜買う前に確認したいポイント",
        "slug": slug,
        "category": product["category"] or "おすすめ",
        "meta_description": f"{name}を検討する方向けに、主なチェック項目・向いている人・購入前の注意点を客観的に整理します。",
        "hero_lead": f"{name}が気になっているけれど、他の製品と何が違うのか迷っていませんか？本記事では購入前にチェックすべき基準を整理しました。",
        "body_html": (
            f"<h2>{html.escape(name)}を選ぶ前に確認したい基準</h2>"
            f"<p>{html.escape(product['specs_hint'] or '用途・サイズ・予算の3点を整理すると失敗を防ぎやすくなります。')}</p>"
            "{{PRODUCT_CARD}}"
            "<h2>メリットと注意点</h2>"
            "<table><thead><tr><th>項目</th><th>確認ポイント</th></tr></thead>"
            "<tbody><tr><td>価格・在庫</td><td>変動するため必ずリンク先で最新情報をご確認ください</td></tr>"
            "<tr><td>保証・返品条件</td><td>販売元・ショップ規約を事前に確認しましょう</td></tr></tbody></table>"
            "<h2>向いている人・向いていない人</h2>"
            "<ul><li><strong>向いている人：</strong>用途と予算の優先順位が明確な方</li>"
            "<li><strong>向いていない人：</strong>実物を店頭で確認しないと判断しにくい方</li></ul>"
        ),
        "faq": [
            {"q": "最新の価格はどこで確認できますか？", "a": "価格や在庫は変動するため、記事内の公式リンク先をご確認ください。"},
            {"q": "購入前に見落としやすい点は？", "a": "送料・納期・販売元ショップの保証条件をあわせて確認することをおすすめします。"},
        ],
        "x_post_text": f"{name[:40]}を選ぶ前に確認したいポイントを整理しました。 #PR #{(product['category'] or 'レビュー').replace(' ', '')}",
    }


def validate_article(article: dict[str, Any]) -> None:
    for k in ("title", "slug", "category", "meta_description", "hero_lead", "body_html"):
        if not str(article.get(k, "")).strip():
            raise ValueError(f"必須フィールドが欠落: {k}")

    body = str(article["body_html"])
    for pat in DISALLOWED_PATTERNS:
        if re.search(pat, body, re.IGNORECASE):
            raise ValueError(f"禁止HTMLパターンを検出: {pat}")

    if re.search(r"<a\b", body, re.IGNORECASE):
        raise ValueError("本文HTML内に<a>タグが含まれています（URL捏造防止のため禁止）")

    plain = re.sub(r"<[^>]+>", "", body).replace("{{PRODUCT_CARD}}", "")
    min_chars = int(os.environ.get("MIN_BODY_CHARS", "100"))
    if len(plain.strip()) < min_chars:
        raise ValueError(f"本文が短すぎます ({len(plain.strip())}文字 < {min_chars}文字)")


def sanitize_slug(raw_slug: str, product_id: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", raw_slug.lower()).strip("-")
    if not s:
        s = re.sub(r"[^a-z0-9-]+", "-", product_id.lower()).strip("-") or "post"
    return f"{dt.date.today().strftime('%Y%m%d')}-{s[:60]}"


def render_product_card(product: dict[str, str]) -> str:
    name = html.escape(product["product_name"])
    url = html.escape(product["affiliate_url"], quote=True)
    price = html.escape(product["price_note"] or "最新価格・在庫はリンク先でご確認ください")
    net = product["network"].lower()
    btn_label = {
        "amazon": "Amazonで詳細を見る（PR）",
        "rakuten": "楽天市場で詳細を見る（PR）",
    }.get(net, "公式サイトで詳細を見る（PR）")

    img_html = ""
    if product.get("image_url", "").startswith(("https://", "http://")):
        img_src = html.escape(product["image_url"], quote=True)
        img_html = f'<img src="{img_src}" alt="{name}" loading="lazy" class="card-img">'

    return f"""
<aside class="product-card">
  {img_html}
  <div class="card-body">
    <p class="card-kicker">※アフィリエイト広告（PR）</p>
    <p class="card-title">{name}</p>
    <p class="card-price">{price}</p>
    <a class="card-btn" href="{url}" target="_blank" rel="sponsored noopener noreferrer">{btn_label}</a>
  </div>
</aside>
""".strip()


def build_disclosure_box(network: str) -> str:
    amazon_line = ""
    if network.lower() == "amazon" or os.environ.get("INCLUDE_AMAZON_ASSOCIATE_STATEMENT", "0") == "1":
        amazon_line = " Amazonのアソシエイトとして、適格販売により収入を得ています。"
    return f"""
<div class="disclosure-box" role="note" aria-label="広告およびAI利用に関する表記">
  <strong>【PR・広告表記】</strong>本記事はアフィリエイト広告を利用しています。{amazon_line}<br>
  <strong>【AI利用の開示】</strong>本記事の構成・下書き作成には生成AIを活用しており、最新の価格・在庫・仕様・規約は必ず各リンク先の公式ページでご確認ください。
</div>
""".strip()


BASE_CSS = """
:root { --bg:#fafafa; --fg:#1f2937; --muted:#6b7280; --card:#fff; --accent:#2563eb; --border:#e5e7eb; }
* { box-sizing: border-box; }
body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Hiragino Sans","Noto Sans JP",sans-serif; background:var(--bg); color:var(--fg); line-height:1.8; }
.wrap { max-width:780px; margin:0 auto; padding:24px 16px 64px; }
header { border-bottom:1px solid var(--border); padding-bottom:12px; margin-bottom:24px; }
header a { color:var(--fg); text-decoration:none; font-weight:700; font-size:1.1rem; }
.disclosure-box { background:#f3f4f6; border-left:4px solid #6b7280; padding:12px 14px; font-size:.86rem; color:#374151; margin:16px 0 24px; border-radius:6px; }
h1 { font-size:1.65rem; line-height:1.4; margin:8px 0 12px; }
h2 { font-size:1.25rem; margin:32px 0 12px; padding-bottom:6px; border-bottom:2px solid var(--border); }
.meta { font-size:.85rem; color:var(--muted); margin-bottom:8px; }
.lead { font-size:1.03rem; background:#fff; padding:16px; border-radius:8px; border:1px solid var(--border); }
.product-card { display:flex; gap:16px; align-items:center; background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; margin:24px 0; box-shadow:0 2px 6px rgba(0,0,0,.04); flex-wrap:wrap; }
.card-img { width:120px; height:120px; object-fit:contain; border-radius:6px; background:#fff; }
.card-body { flex:1; min-width:220px; }
.card-kicker { margin:0; font-size:.75rem; color:var(--muted); }
.card-title { margin:4px 0; font-weight:700; }
.card-price { margin:0 0 10px; font-size:.85rem; color:var(--muted); }
.card-btn { display:inline-block; background:var(--accent); color:#fff; text-decoration:none; padding:10px 18px; border-radius:6px; font-weight:700; font-size:.92rem; }
table { width:100%; border-collapse:collapse; margin:16px 0; background:#fff; }
th,td { border:1px solid var(--border); padding:10px; text-align:left; font-size:.92rem; }
th { background:#f3f4f6; }
.faq dt { font-weight:700; margin-top:14px; }
.faq dd { margin:4px 0 0 0; color:#374151; }
.post-list { list-style:none; padding:0; display:grid; gap:14px; }
.post-list li { background:#fff; border:1px solid var(--border); border-radius:8px; padding:16px; }
.post-list a { color:var(--accent); text-decoration:none; font-weight:700; font-size:1.05rem; }
footer { margin-top:48px; padding-top:16px; border-top:1px solid var(--border); font-size:.82rem; color:var(--muted); }
""".strip()


def render_page_shell(site_title: str, page_title: str, desc: str, canonical: str, home_href: str, inner_html: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{html.escape(page_title)}</title>
  <meta name="description" content="{html.escape(desc)}">
  <link rel="canonical" href="{html.escape(canonical)}">
  <style>{BASE_CSS}</style>
</head>
<body>
  <div class="wrap">
    <header><a href="{html.escape(home_href)}">{html.escape(site_title)}</a></header>
    <main>{inner_html}</main>
    <footer>
      <p>当サイトはアフィリエイト広告を利用し、記事作成の一部に生成AIを活用しています。価格・仕様・在庫状況は必ずリンク先の公式情報をご確認ください。</p>
      <p>&copy; {dt.date.today().year} {html.escape(site_title)}</p>
    </footer>
  </div>
</body>
</html>
"""


def write_post_and_rebuild_site(conn: sqlite3.Connection, product: dict[str, str], article: dict[str, Any], cost: float, status: str) -> Path:
    POSTS_DIR.mkdir(parents=True, exist_ok=True)
    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)

    site_title = os.environ.get("SITE_TITLE", "比較・選び方ガイド")
    base_url = os.environ.get("SITE_BASE_URL", "https://example.github.io/auto-affiliate").rstrip("/")
    today = dt.date.today().isoformat()
    slug = sanitize_slug(str(article["slug"]), product["id"])

    card_html = render_product_card(product)
    body_html = str(article["body_html"])
    placeholder_count = body_html.count("{{PRODUCT_CARD}}")
    if placeholder_count > 0:
        body_html = body_html.replace("{{PRODUCT_CARD}}", card_html, 2).replace("{{PRODUCT_CARD}}", "")
        if placeholder_count == 1:
            body_html += "\n" + card_html
    else:
        body_html = card_html + "\n" + body_html + "\n" + card_html

    faq_items = article.get("faq") or []
    faq_html = ""
    if isinstance(faq_items, list) and faq_items:
        pairs = "".join(
            f"<dt>Q. {html.escape(str(item.get('q', '')))}</dt><dd>A. {html.escape(str(item.get('a', '')))}</dd>"
            for item in faq_items if isinstance(item, dict) and item.get("q") and item.get("a")
        )
        if pairs:
            faq_html = f'<section class="faq"><h2>よくある質問</h2><dl>{pairs}</dl></section>'

    disclosure = build_disclosure_box(product["network"])
    inner = f"""
<article>
  <p class="meta">公開日: {today} / カテゴリ: {html.escape(str(article['category']))}</p>
  <h1>{html.escape(str(article['title']))}</h1>
  {disclosure}
  <p class="lead">{html.escape(str(article['hero_lead']))}</p>
  {body_html}
  {faq_html}
</article>
""".strip()

    canonical = f"{base_url}/posts/{slug}.html"
    page_html = render_page_shell(
        site_title=site_title,
        page_title=f"{article['title']} | {site_title}",
        desc=str(article["meta_description"]),
        canonical=canonical,
        home_href="../index.html",
        inner_html=inner,
    )
    post_path = POSTS_DIR / f"{slug}.html"
    post_path.write_text(page_html, encoding="utf-8")

    x_text = str(article.get("x_post_text", "")).strip()
    if x_text:
        (OUTBOX_DIR / f"{slug}_x.txt").write_text(f"{x_text}\n{canonical}\n", encoding="utf-8")

    conn.execute(
        """
        INSERT OR REPLACE INTO posts
        (slug, product_id, title, category, meta_description, affiliate_url, network, status, cost_usd, published_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (slug, product["id"], str(article["title"]), str(article["category"]),
         str(article["meta_description"]), product["affiliate_url"], product["network"], status, cost, today),
    )
    conn.commit()

    query = (
        "SELECT slug, title, category, meta_description, published_at FROM posts "
        "WHERE status = 'published' ORDER BY published_at DESC, rowid DESC"
        if status == "published"
        else "SELECT slug, title, category, meta_description, published_at FROM posts "
             "ORDER BY published_at DESC, rowid DESC"
    )
    rows = conn.execute(query).fetchall()
    list_items = "\n".join(
        f'<li><p class="meta">{html.escape(r[4])} / {html.escape(r[2])}</p>'
        f'<a href="posts/{html.escape(r[0])}.html">{html.escape(r[1])}</a>'
        f'<p>{html.escape(r[3])}</p></li>'
        for r in rows
    ) or "<li>記事準備中です。</li>"

    index_inner = f"""
<h1>{html.escape(site_title)}</h1>
<div class="disclosure-box"><strong>【PR表記】</strong>当サイトはアフィリエイト広告を利用しています。また、記事作成の一部に生成AIを活用しています。</div>
<ul class="post-list">{list_items}</ul>
""".strip()
    (SITE_DIR / "index.html").write_text(
        render_page_shell(site_title, site_title, f"{site_title}の記事一覧", f"{base_url}/", "./index.html", index_inner),
        encoding="utf-8",
    )

    urls_xml = "\n".join(
        f"  <url><loc>{html.escape(base_url)}/posts/{html.escape(r[0])}.html</loc><lastmod>{html.escape(r[4])}</lastmod></url>"
        for r in rows
    )
    sitemap = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{html.escape(base_url)}/</loc></url>
{urls_xml}
</urlset>
"""
    (SITE_DIR / "sitemap.xml").write_text(sitemap, encoding="utf-8")
    (SITE_DIR / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {base_url}/sitemap.xml\n", encoding="utf-8")
    return post_path


def git_publish(slug_title: str) -> None:
    subprocess.run(["git", "add", "site/"], cwd=ROOT, check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT)
    if diff.returncode == 0:
        log("変更がないためgit commitスキップ")
        return
    subprocess.run(["git", "commit", "-m", f"auto: publish {slug_title[:50]}"], cwd=ROOT, check=True)
    subprocess.run(["git", "push"], cwd=ROOT, check=True)
    log("GitHubへpush完了（GitHub Pagesへ自動反映されます）")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="ローカル生成のみ（git pushしない）")
    parser.add_argument("--publish", action="store_true", help="生成後にgit pushで公開")
    parser.add_argument("--sync-rakuten", action="store_true", help="楽天商品検索APIで台帳を補充")
    parser.add_argument("--mock", action="store_true", help="claude CLIを呼ばずモック記事で動作確認")
    args = parser.parse_args()

    load_env(ENV_PATH)
    conn = init_db()

    if args.sync_rakuten:
        sync_rakuten_products()

    product = pick_next_product(conn)
    if not product:
        log("未公開の商品がありません。products.csv に商品を追加するか、--sync-rakuten を設定してください。")
        return 0

    if not args.mock and os.environ.get("SKIP_URL_CHECK", "0") != "1":
        if not check_url_alive(product["affiliate_url"]):
            notify_discord(f"[停止] リンク切れを検知: {product['id']} / {product['affiliate_url']}")
            return 1

    try:
        if args.mock:
            article, cost = build_mock_article(product), 0.0
        else:
            prompt = build_prompt(product)
            article, cost = call_claude_cli(prompt)
        validate_article(article)
    except Exception as e:
        log(f"記事生成/検証エラー: {e}")
        notify_discord(f"[失敗] 記事生成/検証エラー ({product['id']}): {e}")
        return 1

    auto_publish = args.publish and not args.dry_run
    status = "published" if auto_publish else "dry_run"
    post_path = write_post_and_rebuild_site(conn, product, article, cost, status)
    log(f"生成完了 [{status}]: {post_path} (cost=${cost:.4f})")

    if auto_publish:
        try:
            git_publish(str(article["title"]))
            notify_discord(f"[公開] {article['title']} (${cost:.4f})")
        except Exception as e:
            log(f"Git公開エラー: {e}")
            notify_discord(f"[失敗] Git公開エラー: {e}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())