#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PageSpeed Insights API (v5) 一括診断サンプル

入力CSV（列: 店舗名, 住所, URL）の各URLを PSI API でモバイル診断し、
Performanceスコア / LCP / CLS / INP を追記したCSVを出力する。

依存: Python 3.8+ 標準ライブラリのみ（urllib を使用）

使い方:
  python psi_check.py                         # sample_input.csv -> output.csv
  python psi_check.py input.csv result.csv    # 入出力を指定
  python psi_check.py input.csv result.csv --interval 5 --timeout 120
"""
import argparse
import csv
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PSI_ENDPOINT = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"

# 入力CSVの必須列
INPUT_COLUMNS = ["店舗名", "住所", "URL"]
# 追加する出力列（「指標ソース」は値の出所を明示するための補助列）
OUTPUT_EXTRA_COLUMNS = ["スコア", "LCP", "CLS", "INP", "指標ソース", "取得成否", "エラーメッセージ"]
# リトライ対象のHTTPステータス（レート制限・サーバ側一時エラー）
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


# ---------------------------------------------------------------------------
# URL検証
# ---------------------------------------------------------------------------
def normalize_url(raw):
    """URLを検証・正規化する。不正なら ValueError を送出。

    - 前後の空白を除去
    - スキーム省略時は https:// を補完
    - http/https 以外、ホスト名なし、空白を含むものは不正扱い
    """
    url = (raw or "").strip()
    if not url:
        raise ValueError("URLが空です")
    if "://" not in url:
        url = "https://" + url
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"未対応のスキームです: {parsed.scheme}")
    host = parsed.hostname or ""
    if not host or "." not in host or " " in url:
        raise ValueError(f"URLの形式が不正です: {raw}")
    return url


# ---------------------------------------------------------------------------
# PSI API 呼び出し
# ---------------------------------------------------------------------------
class PsiError(Exception):
    """PSI呼び出しの失敗（メッセージはCSVのエラー列にそのまま書く）"""


def call_psi(url, api_key=None, strategy="mobile", timeout=90, max_retries=2, backoff=10):
    """PSI API を呼び出してレスポンスJSON(dict)を返す。失敗時は PsiError。

    429 / 5xx / タイムアウトは max_retries 回まで待機してリトライする。
    """
    params = {"url": url, "strategy": strategy, "category": "performance"}
    if api_key:
        params["key"] = api_key
    request_url = PSI_ENDPOINT + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(request_url, headers={"Accept": "application/json"})
    last_error = "不明なエラー"
    for attempt in range(max_retries + 1):
        if attempt > 0:
            wait = backoff * attempt
            print(f"    リトライ{attempt}/{max_retries}（{wait}秒待機）: {last_error}", file=sys.stderr)
            time.sleep(wait)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_error = f"HTTP{e.code}: {_extract_api_error(e)}"
            if e.code not in RETRYABLE_STATUS:
                raise PsiError(last_error)  # 400（対象URL到達不可など）はリトライしない
            if e.code == 429 and "per day" in last_error:
                raise PsiError(last_error)  # 1日あたりの上限超過は待っても回復しないので即終了
        except (socket.timeout, TimeoutError):
            last_error = f"タイムアウト（{timeout}秒）"
        except urllib.error.URLError as e:
            reason = e.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                last_error = f"タイムアウト（{timeout}秒）"
            else:
                last_error = f"通信エラー: {reason}"
        except json.JSONDecodeError as e:
            raise PsiError(f"レスポンスJSONの解析に失敗: {e}")
    raise PsiError(last_error)


def _extract_api_error(http_error):
    """HTTPError の本文から PSI のエラーメッセージを取り出す"""
    try:
        body = json.loads(http_error.read().decode("utf-8"))
        msg = body.get("error", {}).get("message", "")
        return msg.replace("\n", " ")[:300] or http_error.reason
    except Exception:
        return str(http_error.reason)


# ---------------------------------------------------------------------------
# 指標の抽出
# ---------------------------------------------------------------------------
def extract_metrics(data):
    """PSIレスポンスからスコアと各指標を取り出す。

    優先順位:
    1. フィールドデータ（CrUX: 実ユーザー計測, p75値）
       - URL単位(loadingExperience) → なければオリジン単位(originLoadingExperience)
    2. ラボデータ（Lighthouse）
       - INP はラボで計測できないため、代替として TBT(Total Blocking Time) を使う

    戻り値: dict(score, lcp, cls, inp, source)
    lcp / inp は「ミリ秒」、cls は単位なしの数値。取得できない値は None。
    """
    lh = data.get("lighthouseResult", {}) or {}
    perf = (lh.get("categories", {}) or {}).get("performance", {}) or {}
    raw_score = perf.get("score")
    score = round(raw_score * 100) if isinstance(raw_score, (int, float)) else None
    result = {"score": score, "lcp": None, "cls": None, "inp": None, "source": ""}
    sources = []
    # --- 1. フィールドデータ ---
    field_metrics, field_label = {}, ""
    for key, label in (("loadingExperience", "field(URL)"), ("originLoadingExperience", "field(origin)")):
        m = (data.get(key) or {}).get("metrics") or {}
        if m:
            field_metrics, field_label = m, label
            break

    def field_value(name):
        v = (field_metrics.get(name) or {}).get("percentile")
        return v if isinstance(v, (int, float)) else None

    lcp = field_value("LARGEST_CONTENTFUL_PAINT_MS")
    cls = field_value("CUMULATIVE_LAYOUT_SHIFT_SCORE")
    inp = field_value("INTERACTION_TO_NEXT_PAINT")
    if cls is not None:
        cls = cls / 100.0  # CrUX の CLS は 100倍された整数で返る
    # --- 2. ラボデータで補完 ---
    audits = lh.get("audits", {}) or {}

    def lab_value(audit_id):
        v = (audits.get(audit_id) or {}).get("numericValue")
        return v if isinstance(v, (int, float)) else None

    if lcp is not None:
        sources.append(f"LCP={field_label}")
    else:
        lcp = lab_value("largest-contentful-paint")
        if lcp is not None:
            sources.append("LCP=lab")
    if cls is not None:
        sources.append(f"CLS={field_label}")
    else:
        cls = lab_value("cumulative-layout-shift")
        if cls is not None:
            sources.append("CLS=lab")
    if inp is not None:
        sources.append(f"INP={field_label}")
    else:
        inp = lab_value("total-blocking-time")
        if inp is not None:
            sources.append("INP=lab TBT(代替)")
    result.update(lcp=lcp, cls=cls, inp=inp, source="; ".join(sources))
    return result


def format_ms(v):
    return "" if v is None else str(int(round(v)))


def format_cls(v):
    return "" if v is None else f"{v:.3f}"


# ---------------------------------------------------------------------------
# AI要約（今回は未実装のスタブ）
# ---------------------------------------------------------------------------
def summarize_with_ai(row, psi_data):
    """診断結果をAIで営業向けに要約する（後から実装する差し込み口）。

    Args:
        row: 出力行の dict（店舗名, 住所, URL, スコア, LCP, ... を含む）
        psi_data: PSI APIの生レスポンス(dict)。失敗行では None。

    Returns:
        要約文字列。未実装のため現在は空文字を返す。

    実装時の想定:
        - psi_data["lighthouseResult"]["audits"] から改善提案(opportunity)を抽出
        - LLM APIに渡して「営業トーク用の改善ポイント3行」などを生成
        - main() 側で OUTPUT_EXTRA_COLUMNS に "AI要約" を追加して書き出す
    """
    return ""


# ---------------------------------------------------------------------------
# メイン処理
# ---------------------------------------------------------------------------
def process_row(row, api_key, timeout, max_retries):
    """1行分を処理し、追加列を埋めた dict を返す（例外は投げない）"""
    out = dict(row)
    for col in OUTPUT_EXTRA_COLUMNS:
        out[col] = ""
    psi_data = None
    try:
        url = normalize_url(row.get("URL"))
        psi_data = call_psi(url, api_key=api_key, timeout=timeout, max_retries=max_retries)
        m = extract_metrics(psi_data)
        out.update({
            "スコア": "" if m["score"] is None else str(m["score"]),
            "LCP": format_ms(m["lcp"]),
            "CLS": format_cls(m["cls"]),
            "INP": format_ms(m["inp"]),
            "指標ソース": m["source"],
            "取得成否": "成功",
        })
        if m["score"] is None:
            out["取得成否"] = "一部失敗"
            out["エラーメッセージ"] = "Performanceスコアを取得できませんでした"
    except ValueError as e:
        out.update({"取得成否": "失敗", "エラーメッセージ": f"URL不正: {e}"})
    except PsiError as e:
        out.update({"取得成否": "失敗", "エラーメッセージ": str(e)})
    except Exception as e:  # 想定外の例外でも全体は止めない
        out.update({"取得成否": "失敗", "エラーメッセージ": f"想定外のエラー: {type(e).__name__}: {e}"})
    _ = summarize_with_ai(out, psi_data)  # 現在はスタブ（結果は未使用）
    return out


def read_input(path):
    # utf-8-sig: Excelで保存したBOM付きCSVにも対応
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        header = reader.fieldnames or []
        missing = [c for c in INPUT_COLUMNS if c not in header]
        if missing:
            raise SystemExit(f"入力CSVに必須列がありません: {missing}（現在の列: {header}）")
        return header, list(reader)


def main():
    parser = argparse.ArgumentParser(description="PageSpeed Insights 一括診断（モバイル）")
    parser.add_argument("input", nargs="?", default="sample_input.csv", help="入力CSV（既定: sample_input.csv）")
    parser.add_argument("output", nargs="?", default="output.csv", help="出力CSV（既定: output.csv）")
    parser.add_argument("--interval", type=float, default=3.0, help="リクエスト間隔（秒、既定: 3）")
    parser.add_argument("--timeout", type=float, default=90.0, help="1リクエストのタイムアウト（秒、既定: 90）")
    parser.add_argument("--retries", type=int, default=2, help="429/5xx/タイムアウト時のリトライ回数（既定: 2）")
    args = parser.parse_args()
    api_key = os.environ.get("PSI_API_KEY", "").strip() or None
    if api_key is None:
        print("[注意] PSI_API_KEY が未設定のため、キーなしで実行します（429になりやすいです）", file=sys.stderr)
    header, rows = read_input(args.input)
    fieldnames = header + [c for c in OUTPUT_EXTRA_COLUMNS if c not in header]
    print(f"{len(rows)}件を処理します: {args.input} -> {args.output}")
    ok = 0
    # 1行ごとに書き出し・flush するので、途中で中断してもそこまでの結果は残る
    with open(args.output, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for i, row in enumerate(rows, 1):
            if i > 1:
                time.sleep(args.interval)  # レート配慮
            name = row.get("店舗名", "")
            print(f"[{i}/{len(rows)}] {name} {row.get('URL', '')}")
            out = process_row(row, api_key, args.timeout, args.retries)
            writer.writerow(out)
            f.flush()
            if out["取得成否"] == "成功":
                ok += 1
                print(f"    -> スコア={out['スコア']} LCP={out['LCP']}ms CLS={out['CLS']} INP={out['INP']}ms")
            else:
                print(f"    -> {out['取得成否']}: {out['エラーメッセージ']}")
    print(f"完了: 成功{ok}/{len(rows)}件。出力: {args.output}")


if __name__ == "__main__":
    main()
