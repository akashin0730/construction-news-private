"""Google News の RSS 検索で建設業ニュースの見出しとリンクを集める（個人用・非公開）。

本文は取らない。1記事 = 見出し・媒体名・日付・Google News のリンク・媒体のドメイン・当たった検索語。
関連企業とテーマは公開リポジトリ construction-db の scripts/news.py（名寄せ）と news_themes.json を使う。

  python scripts/gnews.py daily                    # 各語の直近2日
  python scripts/gnews.py backfill --minutes 100   # 過去分（2012年〜）を少しずつ。進み具合は build/gnews_progress.json
  python scripts/gnews.py deep [--theme ai]        # テーマの深掘り: その曜日のテーマ（公開側 ontology/deep.yaml の gnews）を直近8日、1日ずつ
  python scripts/gnews.py build                    # 名寄せ・テーマ付けして Parquet

Google 側の制限（429）に当たらないよう 1回ごとに間を空け、429 が続いたらその回は止めて次回に続ける。
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
import random
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
PUB = Path(os.environ.get("PUBLIC_REPO", ROOT / "_public"))  # 公開リポジトリのチェックアウト先
RAW, RAW_GZ, PROG = BUILD / "gnews_raw.jsonl", BUILD / "gnews_raw.jsonl.gz", BUILD / "gnews_progress.json"
JST = dt.timezone(dt.timedelta(hours=9))
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
START = dt.date(2012, 1, 1)
CAP = 100  # Google News RSS が1回に返す上限。これに達した期間は細かく分ける


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def now():
    return dt.datetime.now(JST).replace(microsecond=0)


class Limited(Exception):
    pass


class Client:
    def __init__(self, interval: float):
        self.interval, self.last, self.calls = interval, 0.0, 0

    def get(self, q: str) -> bytes:
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": q, "hl": "ja", "gl": "JP", "ceid": "JP:ja"})
        for wait in (0, 60, 180, 600):
            if wait:
                log(f"  429: {wait}秒待つ")
                time.sleep(wait)
            time.sleep(max(0.0, self.interval + random.uniform(0, 3) - (time.time() - self.last)))
            self.last = time.time()
            self.calls += 1
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code not in (429, 503):
                    raise
        raise Limited(q)


def parse(body: bytes, query: str, theme: str | None) -> list[dict]:
    out = []
    for it in ET.fromstring(body).iter("item"):
        title = (it.findtext("title") or "").strip()
        src = it.find("source")
        media = (src.text or "").strip() if src is not None else ""
        if media and title.endswith(" - " + media):
            title = title[: -len(media) - 3].strip()
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate")).astimezone(JST).isoformat()
        except (TypeError, ValueError):
            pub = None
        key = unicodedata.normalize("NFKC", title + "|" + media).lower()
        out.append({"id": hashlib.sha1(key.encode()).hexdigest()[:16], "title": title, "media": media,
                    "media_url": src.get("url") if src is not None else None, "url": (it.findtext("link") or "").strip(),
                    "published_at": pub, "query": query, "theme": theme, "fetched_at": now().isoformat()})
    return out


def restore():
    BUILD.mkdir(parents=True, exist_ok=True)
    if RAW_GZ.exists() and not RAW.exists():
        RAW.write_bytes(gzip.decompress(RAW_GZ.read_bytes()))


def append(rows: list[dict]) -> int:
    with open(RAW, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(rows)


def queries() -> list[tuple[str, str | None]]:
    cfg = json.loads((ROOT / "scripts" / "queries.json").read_text(encoding="utf-8"))
    qs = [(t["q"], t["theme"]) for t in cfg["themes"]]
    groups = json.loads((PUB / "public" / "data" / "groups.json").read_text(encoding="utf-8"))["groups"]
    seen = set()
    for g in groups:
        for m in g["members"]:
            if m["corp_no"] not in seen:
                seen.add(m["corp_no"])
                qs.append((f'"{m["short"]}"', None))
    return qs


def cmd_daily(interval: float):
    restore()
    c, n = Client(interval), 0
    try:
        for q, th in queries():
            n += append(parse(c.get(f"{q} when:2d"), q, th))
    except Limited:
        log("::warning::429 が続いたので途中で止めた")
    log(f"直近分 {n} 件（{c.calls} 回）")


WD = "月火水木金土日"


def deep_plans(theme: str | None) -> list[dict]:
    """公開リポジトリの ontology.json（ontology/deep.yaml から作られる）にある深掘りの計画"""
    o = json.loads((PUB / "public" / "data" / "ontology.json").read_text(encoding="utf-8"))
    plans = (o.get("deep") or {}).get("plan") or []
    if theme:
        return [p for p in plans if p["theme"] == theme]
    w = WD[now().date().weekday()]
    return [p for p in plans if p.get("day") == w]


def cmd_deep(theme: str | None, days: int, interval: float):
    """その日のテーマの語を、直近 days 日について1日ずつ探す（1回100件の上限に当たりにくくし、毎日の直近2日より深く拾う）"""
    restore()
    plans = deep_plans(theme)
    if not plans:
        log("今日は深掘りするテーマが無い（週のまとめの日）")
        return
    c, n = Client(interval), 0
    today = now().date()
    try:
        for p in plans:
            m = 0
            for q in p.get("gnews") or []:
                for i in range(days, 0, -1):
                    a, b = today - dt.timedelta(days=i), today - dt.timedelta(days=i - 1)
                    m += append(parse(c.get(f"{q} after:{a.isoformat()} before:{b.isoformat()}"), q, p["theme"]))
            log(f"深掘り {p['theme']}: {len(p.get('gnews') or [])} 語 → {m} 件")
            n += m
    except Limited:
        log("::warning::429 が続いたので途中で止めた")
    log(f"深掘り 計 {n} 件（{c.calls} 回）")


def windows(a: dt.date, b: dt.date, months: int):
    d = a
    while d < b:
        m = d.month - 1 + months
        e = min(dt.date(d.year + m // 12, m % 12 + 1, 1), b)
        yield d, e
        d = e


def cmd_backfill(minutes: float, interval: float):
    """語ごとに 2012年〜今日 を 3か月ずつ。100件に達した期間は1か月→10日に分ける。"""
    restore()
    prog = json.loads(PROG.read_text()) if PROG.exists() else {}
    end = now().date()
    c, n, t0 = Client(interval), 0, time.time()

    def fetch(q, th, a, b, depth):
        nonlocal n
        rows = parse(c.get(f"{q} after:{a.isoformat()} before:{b.isoformat()}"), q, th)
        if len(rows) >= CAP and depth < 2 and (b - a).days > 12:
            for x, y in (windows(a, b, 1) if depth == 0 else
                         [(a + dt.timedelta(days=i), min(a + dt.timedelta(days=i + 10), b)) for i in range(0, (b - a).days, 10)]):
                fetch(q, th, x, y, depth + 1)
        else:
            n += append(rows)

    try:
        for q, th in queries():
            done = dt.date.fromisoformat(prog.get(q, START.isoformat()))
            for a, b in windows(done, end, 3):
                if time.time() - t0 > minutes * 60:
                    raise TimeoutError
                fetch(q, th, a, b, 0)
                prog[q] = b.isoformat()
            log(f"{q}: {prog[q]} まで（累計 {n} 件・{c.calls} 回）")
    except (TimeoutError, Limited) as e:
        log(f"今回はここまで（{type(e).__name__}）")
    finally:
        PROG.write_text(json.dumps(prog, ensure_ascii=False, indent=1))
        near = (end - dt.timedelta(days=7)).isoformat()
        left = sum(1 for q, _ in queries() if prog.get(q, "") < near)
        log(f"過去分 {n} 件（{c.calls} 回）。まだ終わっていない語 {left}")


def cmd_build():
    import duckdb
    sys.path.insert(0, str(PUB / "scripts"))
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    import news  # 公開リポジトリの名寄せ・テーマ

    restore()
    themes = json.loads((PUB / "scripts" / "news_themes.json").read_text(encoding="utf-8"))["themes"]
    pats = [(t["id"], re.compile(t["keywords"]), set(t.get("groups", []))) for t in themes]
    A, group_of = news.build_matcher()
    arts: dict[str, dict] = {}
    with open(RAW, encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            a = arts.setdefault(r["id"], {**r, "queries": set(), "qthemes": set()})
            a["queries"].add(r["query"])
            if r.get("theme"):
                a["qthemes"].add(r["theme"])
            if not a.get("published_at") and r.get("published_at"):
                a["published_at"] = r["published_at"]
    out, links = [], []
    for a in arts.values():
        t = unicodedata.normalize("NFKC", a["title"])
        comps = news.match_companies(A, a["title"])
        grp = set().union(*[group_of.get(c, set()) for c, _ in comps]) if comps else set()
        tags = [i for i, p, g in pats if p.search(t) or (grp & g)]
        tags += [x for x in sorted(a.pop("qthemes")) if x not in tags]
        a.update(themes=",".join(tags), corp_nos=",".join(c for c, _ in comps), queries="|".join(sorted(a.pop("queries"))),
                 date=(a["published_at"] or a["fetched_at"])[:10])
        a.pop("query", None), a.pop("theme", None)
        out.append(a)
        links += [{"corp_no": c, "id": a["id"], "matched": w} for c, w in comps]
    j1, j2 = BUILD / "gnews_articles.jsonl", BUILD / "gnews_company.jsonl"
    j1.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in out), encoding="utf-8")
    j2.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in links) or "", encoding="utf-8")
    con = duckdb.connect()
    con.execute(f"""COPY (SELECT id, CAST(date AS DATE) date, title, media, media_url, url, themes, corp_nos, queries,
                                 CAST(published_at AS TIMESTAMPTZ) published_at, CAST(fetched_at AS TIMESTAMPTZ) fetched_at
                          FROM read_json('{j1}', format='newline_delimited') ORDER BY date DESC)
                    TO '{BUILD / "gnews_articles.parquet"}' (FORMAT parquet, COMPRESSION zstd)""")
    if links:
        con.execute(f"COPY (SELECT * FROM read_json('{j2}', format='newline_delimited')) TO '{BUILD / 'gnews_company.parquet'}' (FORMAT parquet)")
    a = f"'{BUILD / 'gnews_articles.parquet'}'"
    stats = {"built_at": now().isoformat(), "articles": len(out), "company_links": len(links),
             "by_year": {str(y): k for y, k in con.execute(f"SELECT year(date), count(*) FROM {a} GROUP BY 1 ORDER BY 1").fetchall()},
             "top_media": dict(con.execute(f"SELECT media, count(*) FROM {a} GROUP BY 1 ORDER BY 2 DESC LIMIT 30").fetchall())}
    (BUILD / "gnews_stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    log(json.dumps(stats, ensure_ascii=False, indent=1))
    RAW_GZ.write_bytes(gzip.compress(RAW.read_bytes()))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daily"); d.add_argument("--interval", type=float, default=10)
    b = sub.add_parser("backfill"); b.add_argument("--minutes", type=float, default=100); b.add_argument("--interval", type=float, default=10)
    t = sub.add_parser("deep"); t.add_argument("--theme"); t.add_argument("--days", type=int, default=8); t.add_argument("--interval", type=float, default=10)
    sub.add_parser("build")
    x = ap.parse_args()
    if x.cmd == "daily":
        cmd_daily(x.interval)
    elif x.cmd == "backfill":
        cmd_backfill(x.minutes, x.interval)
    elif x.cmd == "deep":
        cmd_deep(x.theme, x.days, x.interval)
    else:
        cmd_build()


if __name__ == "__main__":
    main()
