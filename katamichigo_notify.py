# -*- coding: utf-8 -*-
"""
トヨタレンタカー「片道GO!」新着チェッカー（見たい区間は ROUTES で設定）
新しい車が掲載されたら Discord に通知します。

使い方:
  このファイルをダブルクリックするだけ。
  初回は必要な部品を自動で入れ、DiscordのウェブフックURLを聞いてきます。
  （コマンドで動かす場合: python katamichigo_notify.py  / --once で1回だけ / --test でテスト通知）
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


INTERACTIVE = sys.stdin is not None and sys.stdin.isatty()


def pause_and_exit(code=1):
    if INTERACTIVE:
        try:
            input("\nEnterキーを押すと閉じます…")
        except Exception:
            pass
    sys.exit(code)


def ensure_packages():
    """requests と beautifulsoup4 が無ければ自動でインストールする。"""
    try:
        import requests  # noqa: F401
        import bs4  # noqa: F401
        return
    except ImportError:
        pass
    print("必要な部品（requests, beautifulsoup4）をインストールしています…")
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--user",
                               "requests", "beautifulsoup4"])
    except Exception as e:
        print(f"インストールに失敗しました: {e}")
        print("コマンドプロンプトで  py -m pip install requests beautifulsoup4  を実行してから、もう一度開いてください。")
        pause_and_exit()
    import site
    import importlib
    try:
        sys.path.append(site.getusersitepackages())
    except Exception:
        pass
    importlib.invalidate_caches()


ensure_packages()
import requests  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402

# ===== 設定 =====
DISCORD_WEBHOOK_URL = ""            # 空のままでOK（初回に画面で聞きます）
CHECK_INTERVAL_MINUTES = 5          # チェック間隔（分）。短くしすぎないでください
# 見たい区間: (表示名, 出発側の言葉, 返却側の言葉)
#   出発側は「出発店舗名＋所在地」、返却側は「返却店舗名」に、どれか1つが含まれていれば対象
#   ※愛知の店は「トヨタレンタリース愛知」と「トヨタレンタリース名古屋」の2社があります
AICHI_RETURN = ["愛知", "名古屋"]
ROUTES = [
    ("愛知→大阪", ["愛知県"], ["大阪"]),  # 大阪・新大阪の両方
    ("愛知→トヨタモビリティサービス", ["愛知県"], ["トヨタモビリティサービス"]),
    ("トヨタモビリティサービス→愛知", ["トヨタモビリティサービス"], AICHI_RETURN),
    ("愛知→京都", ["愛知県"], ["京都"]),
    ("京都→愛知", ["京都府"], AICHI_RETURN),
]
NOTIFY_ON_FIRST_RUN = True          # 初回起動時、今出ている車も通知するか
# ================

PAGE_URL = "https://cp.toyota.jp/rentacar/"
STATE_FILE = Path(__file__).with_name("katamichigo_seen.json")
SETTINGS_FILE = Path(__file__).with_name("katamichigo_settings.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
}


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


PHONE_RE = re.compile(r"0\d{1,4}-\d{1,4}-\d{3,4}")
PERIOD_RE = re.compile(r"\d{4}年 ?\d+月 ?\d+日 ?～ ?\d+月 ?\d+日")
# 「受付終了」の車に付いていそうな class 名
CLOSED_CLASS_RE = re.compile(
    r"^(is[-_]|c[-_]|p[-_]|js[-_])?(end|ended|close|closed|sold|soldout|sold[-_]out|finish|finished|"
    r"full|disabled?|done|over|uketsuke|uketsukesyuryo|uketsukeshuryo|syuryo|shuryo|manten|off|gray|grey)$",
    re.I)
CLOSED_WORD_RE = re.compile(
    r"受付終了|満車|sold|close|finish|uketsuke|syuryo|shuryo|(^|[_\-/])end([_\-.]|$)", re.I)


def norm(s):
    s = s.replace("　", " ")
    s = re.sub(r"[〜~]", "～", s)
    return re.sub(r"\s+", " ", s).strip()


def fetch_soup():
    r = requests.get(PAGE_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    r.encoding = r.apparent_encoding or "utf-8"
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup(["script", "noscript"]):
        tag.decompose()
    return soup


def find_car_elements(soup):
    """車1台ぶんの要素（li や tr など）を探す。"""
    elements = []
    seen_ids = set()
    for node in soup.find_all(string=re.compile("返却可能店舗")):
        if "一覧" in node or node.find_parent(["style", "script"]):
            continue
        el = node.parent
        while el is not None:
            t = norm(el.get_text(" "))
            if t.count("返却可能店舗") > 1:
                el = None  # 複数台を含む大きな要素まで来てしまった
                break
            if PHONE_RE.search(t) and PERIOD_RE.search(t):
                break
            el = el.parent
        if el is not None and id(el) not in seen_ids:
            seen_ids.add(id(el))
            elements.append(el)
    return elements


def is_closed(el):
    """「受付終了」になっている車か判定する。"""
    if "受付終了" in el.get_text(" "):
        return True
    for tag in [el] + el.find_all(True):
        for tok in tag.get("class", []) or []:
            # 実際のページでは受付終了の車に「show-entry-end」が付く
            if CLOSED_CLASS_RE.match(tok) or re.search(r"entry[-_]end", tok, re.I):
                return True
        if tag.name == "img":
            info = " ".join(str(tag.get(a, "")) for a in ("alt", "src", "title"))
            if CLOSED_WORD_RE.search(info):
                return True
        style = str(tag.get("style", ""))
        if "grayscale" in style:
            return True
    return False


def parse_element(el):
    t = norm(el.get_text(" ")).replace("受付終了", " ")
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"^.*?出発 ?店舗 ?", "", t)  # 「出発 店舗」の見出しがあれば外す
    m_dep = re.match(r"(.+?) ?（([^）]+)） ?(?:返却 ?店舗 ?)?(.+?) ?返却可能店舗", t)
    periods = list(PERIOD_RE.finditer(t))
    if not (m_dep and periods):
        return None
    car_name, cond = "", ""
    m_car = re.search(r"車種 ?(.+?) ?車両条件 ?(.*?) ?\d{4}年", t)
    if m_car:
        car_name, cond = m_car.group(1), m_car.group(2)
    else:
        # 見出しが無い表の形: 「（下記参照）」の後ろ〜日付の前が 車種＋条件
        seg = t[m_dep.end():periods[-1].start()]
        seg = re.sub(r"^ ?（下記参照） ?", "", seg)
        seg = PERIOD_RE.sub("", seg)
        seg = re.sub(r"出発期間|さらに詳細をみる|詳細を閉じる", "", seg).strip()
        m2 = re.match(r"(.+?[\d０-９]+)(?= |$) ?(.*)$", seg)
        car_name, cond = (m2.group(1), m2.group(2)) if m2 else (seg, "")
    after = t[periods[-1].end():]
    m_tel = PHONE_RE.search(after)
    tel_name = after[:m_tel.start()].replace("予約電話番号", "").strip() if m_tel else ""
    return {
        "dep_shop": m_dep.group(1).strip(),
        "dep_area": m_dep.group(2).strip(),
        "ret": m_dep.group(3).strip(),
        "period": periods[0].group(0),
        "car": car_name.strip(),
        "cond": cond.strip(),
        "tel_name": tel_name,
        "tel": m_tel.group(0) if m_tel else "",
    }


def parse_cars(soup):
    """ページから車の一覧を取り出す。受付終了の車には closed=True が付く。"""
    cars = {}
    for el in find_car_elements(soup):
        car = parse_element(el)
        if not car:
            continue
        closed = is_closed(el)
        key = f'{car["dep_shop"]}|{car["ret"]}|{car["car"]}|{car["period"]}'
        if key in cars:
            # 同じ車がページに2回載っている場合、どちらかが受付終了なら受付終了扱い
            cars[key]["closed"] = cars[key]["closed"] or closed
        else:
            car["closed"] = closed
            car["_html"] = str(el)[:3000]
            cars[key] = car
    return cars


def route_of(car):
    """見たい区間に当てはまれば区間の表示名を、当てはまらなければ None を返す。"""
    dep = car["dep_shop"] + " " + car["dep_area"]
    for name, dep_words, ret_words in ROUTES:
        if any(w in dep for w in dep_words) and any(w in car["ret"] for w in ret_words):
            return name
    return None


def is_target(car):
    return route_of(car) is not None


def format_car(car):
    lines = [
        f'🚗 **{car["dep_shop"]}**（{car["dep_area"]}）→ {car["ret"]}',
        f'　出発期間: {car["period"]}',
        f'　車種: {car["car"]}',
    ]
    if car["cond"]:
        lines.append(f'　条件: {car["cond"]}')
    if car["tel"]:
        lines.append(f'　☎ {car["tel_name"]} {car["tel"]}')
    return "\n".join(lines)


def send_discord(content):
    if not DISCORD_WEBHOOK_URL.startswith("https://"):
        log("Discord のウェブフックURLが未設定です。設定欄に貼ってください。")
        log("送る予定だった内容:\n" + content)
        return
    # Discord は1メッセージ2000文字まで
    parts, buf = [], ""
    for block in content.split("\n\n"):
        if len(buf) + len(block) + 2 > 1900:
            parts.append(buf)
            buf = ""
        buf += block + "\n\n"
    if buf.strip():
        parts.append(buf)
    for p in parts:
        r = requests.post(DISCORD_WEBHOOK_URL, json={"content": p.strip()}, timeout=30)
        if r.status_code >= 300:
            log(f"Discord送信エラー: {r.status_code} {r.text[:200]}")
        time.sleep(1)


def load_seen():
    try:
        return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    except Exception:
        return None


def save_seen(keys):
    STATE_FILE.write_text(json.dumps(sorted(keys), ensure_ascii=False, indent=1), encoding="utf-8")


def check_once():
    soup = fetch_soup()
    all_cars = parse_cars(soup)
    debug = Path(__file__).with_name("katamichigo_debug.html")
    if not all_cars:
        debug.write_text(str(soup), encoding="utf-8")
        log(f"車の一覧を読み取れませんでした。ページの中身を {debug.name} に保存しました")
        return False
    closed_count = sum(1 for c in all_cars.values() if c["closed"])
    if closed_count == 0:
        # 受付終了の見分けがうまくいっていない可能性があるので、見本を保存しておく
        sample = "\n\n<!-- ===== -->\n\n".join(c["_html"] for c in list(all_cars.values())[:5])
        debug.write_text(sample, encoding="utf-8")
    targets = {k: v for k, v in all_cars.items() if is_target(v) and not v["closed"]}
    closed_targets = sum(1 for v in all_cars.values() if is_target(v) and v["closed"])
    seen = load_seen()
    first_run = seen is None
    new_keys = [k for k in targets if first_run or k not in seen]
    log(f"全{len(all_cars)}台（うち受付終了{closed_count}台）。"
        f"見たい区間 受付中 {len(targets)}台、受付終了 {closed_targets}台（新着 {len(new_keys)}台）")
    if closed_count == 0:
        log(f"※受付終了の車が1台も見つかりませんでした。見分けに失敗しているかもしれないので、"
            f"ページで受付終了の車があるなら {debug.name} を送ってください")

    if new_keys and (not first_run or NOTIFY_ON_FIRST_RUN):
        title = "🆕 片道GO! に新しい車が出ました" if not first_run \
            else "📋 片道GO! 現在の掲載車"
        sections = []
        for name, _, _ in ROUTES:
            keys = [k for k in new_keys if route_of(targets[k]) == name]
            if keys:
                sections.append(f"__**【{name}】**__")
                sections.extend(format_car(targets[k]) for k in keys)
        body = "\n\n".join(sections)
        footer = ("予約は電話のみ。24時間2,200円／48時間4,400円（免責補償料は別）。"
                  f"台数限定なのでお早めに。\n{PAGE_URL}")
        send_discord(f"{title}\n\n{body}\n\n{footer}")

    # 掲載から消えた車は忘れる（再掲載されたらまた通知する）
    save_seen(set(targets.keys()))
    return True


def setup_webhook():
    """ウェブフックURLを設定ファイルから読む。無ければ画面で聞いて保存する。"""
    global DISCORD_WEBHOOK_URL
    if DISCORD_WEBHOOK_URL.startswith("https://"):
        return
    env_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if env_url.startswith("https://"):
        # GitHub Actions では Secrets から渡される
        DISCORD_WEBHOOK_URL = env_url
        return
    try:
        saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get("webhook", "")
        if saved.startswith("https://"):
            DISCORD_WEBHOOK_URL = saved
            return
    except Exception:
        pass
    print("DiscordのウェブフックURLを貼り付けて Enter を押してください。")
    print("（Discordのチャンネル設定 → 連携サービス → ウェブフック → 新しいウェブフック → URLをコピー）")
    while True:
        url = input("URL: ").strip()
        if url.startswith("https://discord.com/api/webhooks/") or url.startswith("https://discordapp.com/api/webhooks/"):
            break
        print("URLの形が違うようです。https://discord.com/api/webhooks/ で始まるURLを貼ってください。")
    DISCORD_WEBHOOK_URL = url
    SETTINGS_FILE.write_text(json.dumps({"webhook": url}), encoding="utf-8")
    send_discord("✅ 片道GO! 通知の設定ができました。このメッセージが届いていればOKです。")
    print("Discordにテスト通知を送りました。届いているか確認してください。\n")


def main():
    setup_webhook()
    if "--test" in sys.argv:
        send_discord("✅ 片道GO! 通知のテストです。届いていれば設定OKです。")
        return
    if "--once" in sys.argv:
        if not check_once():
            sys.exit(1)  # GitHub Actions で失敗として記録させる
        return
    log(f"チェック開始（{CHECK_INTERVAL_MINUTES}分ごと）。止めるときは Ctrl+C")
    fail_count = 0
    while True:
        try:
            ok = check_once()
            fail_count = 0 if ok else fail_count + 1
        except Exception as e:
            fail_count += 1
            log(f"エラー: {e}")
        if fail_count == 3:
            send_discord("⚠️ 片道GO! のページを3回続けて読み取れませんでした。ページを直接確認してください。")
        time.sleep(CHECK_INTERVAL_MINUTES * 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n止めました。")
        pause_and_exit(0)
    except Exception as e:
        print(f"\nエラーで止まりました: {e}")
        pause_and_exit()
