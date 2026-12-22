"""投稿ログ管理 — 重複投稿・未公開下書きの追跡"""

import json
from datetime import date
from pathlib import Path

LOG_FILE = Path(__file__).parent.parent.parent / "output" / "post_log.json"
NOTE_USER_ID = "0928shoki"
# この回数だけ下書きの公開に失敗したら、その下書きは諦めて新規作成に切り替える
DRAFT_FAILURE_LIMIT = 2


class PostLogger:
    """
    投稿状態を output/post_log.json で管理する。

    エントリ構造:
      {
        "{type}_{period}_{sign_en}": {
          "draft_url": "https://editor.note.com/notes/.../edit/",
          "published_url": "https://note.com/0928shoki/n/...",
          "title": "...",
          "price": 980
        }
      }
    type: "daily" | "weekly" | "monthly"
    period: "2026-05-21" (daily) | "2026-05-19" (weekly=月曜日) | "2026-05" (monthly)
    """

    def __init__(self):
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        self._data: dict = {}
        self._load()

    def _load(self):
        if LOG_FILE.exists():
            try:
                with open(LOG_FILE, encoding="utf-8") as f:
                    self._data = json.load(f)
            except Exception:
                self._data = {}

    def _save(self):
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False, indent=2)

    def _key(self, post_type: str, period: str, sign_en: str) -> str:
        return f"{post_type}_{period}_{sign_en}"

    def is_published(self, post_type: str, period: str, sign_en: str) -> bool:
        """公開済みかどうか確認"""
        entry = self._data.get(self._key(post_type, period, sign_en), {})
        url = entry.get("published_url", "")
        return bool(url and f"note.com/{NOTE_USER_ID}/n/" in url)

    def get_draft_url(self, post_type: str, period: str, sign_en: str) -> str | None:
        """下書きURLを返す（なければNone）"""
        entry = self._data.get(self._key(post_type, period, sign_en), {})
        return entry.get("draft_url") or None

    def get_price(self, post_type: str, period: str, sign_en: str) -> int | None:
        entry = self._data.get(self._key(post_type, period, sign_en), {})
        return entry.get("price")

    def record_draft(
        self,
        post_type: str,
        period: str,
        sign_en: str,
        draft_url: str,
        title: str = "",
        price: int = 0,
    ):
        """下書き作成を記録"""
        key = self._key(post_type, period, sign_en)
        entry = self._data.get(key, {})
        entry["draft_url"] = draft_url
        entry["title"] = title
        entry["price"] = price
        entry["publish_failures"] = 0  # 別の下書きになったので失敗回数は数え直す
        self._data[key] = entry
        self._save()

    def record_draft_failure(self, post_type: str, period: str, sign_en: str) -> int:
        """下書きの公開失敗を数えて、累計回数を返す。"""
        key = self._key(post_type, period, sign_en)
        entry = self._data.get(key, {})
        entry["publish_failures"] = entry.get("publish_failures", 0) + 1
        self._data[key] = entry
        self._save()
        return entry["publish_failures"]

    def discard_draft(self, post_type: str, period: str, sign_en: str):
        """公開できない下書きを切り離し、新規作成に切り替えさせる。

        note 側の事情で下書きの公開操作が通らないことがあり、同じ下書きを
        押し続けると永久に公開されない。記事そのものは作り直せば公開できる。
        """
        key = self._key(post_type, period, sign_en)
        entry = self._data.get(key, {})
        entry.pop("draft_url", None)
        entry["publish_failures"] = 0
        self._data[key] = entry
        self._save()

    def record_published(
        self,
        post_type: str,
        period: str,
        sign_en: str,
        published_url: str,
    ):
        """公開完了を記録"""
        key = self._key(post_type, period, sign_en)
        entry = self._data.get(key, {})
        entry["published_url"] = published_url
        self._data[key] = entry
        self._save()


def fetch_published_signs(marker: str, max_pages: int = 8, require_full: bool = False) -> set:
    """note.com 上で、タイトルに marker（日次なら日付、週次なら週ラベル）と星座名の両方を含む
    公開記事の星座(en)を返す。

    post_log は Actions キャッシュ管理のため並走・復元失敗で空になり二重投稿を招く。
    note.com 本体を正として重複を防ぐ。
    """
    return set(fetch_published_sign_urls(marker, max_pages, require_full=require_full))


_contents_cache: dict = {}


def _load_session_state() -> dict | None:
    """投稿と同じ優先順でセッションを読む（暗号化ファイル → 環境変数 → ローカルファイル）。"""
    import base64
    import os

    try:
        from src.publishers import session_store
        state = session_store.load_encrypted()
        if state:
            return state
    except Exception:
        pass
    b64 = os.environ.get("NOTE_SESSION_B64", "").strip()
    if b64:
        return json.loads(base64.b64decode(b64).decode("utf-8"))
    local = LOG_FILE.parent / "note_session.json"
    if local.exists():
        return json.loads(local.read_text(encoding="utf-8"))
    return None


def _all_published_via_login() -> list | None:
    """ログイン済みAPIで全公開記事の (タイトル, key) を取得する。失敗したら None。

    公開APIは1ページ6件しか返さず、全件を見るには数百ページ・数分かかる。
    途中で打ち切ると古いテーマを「未投稿」と誤判定し、丸ごと重複投稿してしまう。
    """
    import time

    import requests

    state = _load_session_state()
    if not state:
        return None
    s = requests.Session()
    for c in state.get("cookies", []):
        if "note.com" in c.get("domain", ""):
            s.cookies.set(c["name"], c["value"], domain=c["domain"], path=c.get("path", "/"))
    items = []
    total = 0
    seen = 0
    try:
        for page in range(1, 200):
            # note は時々 202（中身なし）を返す。間隔を空けて取り直す
            for attempt in range(5):
                r = s.get(
                    "https://note.com/api/v2/note_list/contents",
                    params={"limit": 100, "page": page},
                    headers={"User-Agent": "Mozilla/5.0", "X-Requested-With": "XMLHttpRequest",
                             "Accept": "application/json"},
                    timeout=20,
                )
                if r.status_code == 200:
                    break
                time.sleep(3 * (attempt + 1))
            if r.status_code != 200:
                return None
            data = r.json().get("data", {})
            notes = data.get("notes") or []
            if page == 1:
                total = data.get("totalCount") or 0
            seen += len(notes)
            items += [(n.get("name") or "", n.get("key") or "") for n in notes if n.get("status") == "published"]
            if data.get("isLastPage") or not notes:
                break
    except Exception:
        return None
    # 取得中に記事が削除されるとページがずれて古い記事を取りこぼす（エラーにはならない）。
    # 総件数に届かない一覧は不完全として扱い、部分データで判定しない
    if total and seen < total - 10:
        return None
    return items


class FullListingUnavailable(RuntimeError):
    """全公開記事の一覧を取れなかった（部分的なデータで判定すると重複投稿の危険がある）。"""


def _creator_contents(max_pages: int, require_full: bool = False) -> list:
    """公開記事の (タイトル, key) を新しい順に取得する。

    まずログイン済みAPIで全件を取り、だめなら公開APIで max_pages まで読む。
    同じ実行の中で複数テーマを確かめるため、1回の取得結果を使い回す。
    """
    import requests
    from src.utils.logger import get_logger

    if "all" in _contents_cache:
        return _contents_cache["all"]
    full = _all_published_via_login()
    if full:
        _contents_cache["all"] = full
        return full
    if require_full:
        raise FullListingUnavailable("ログイン済みAPIで全公開記事を取得できませんでした")

    for depth, items in _contents_cache.items():
        if depth >= max_pages:
            return items
    items = []
    try:
        for page in range(1, max_pages + 1):
            r = requests.get(
                f"https://note.com/api/v2/creators/{NOTE_USER_ID}/contents",
                params={"kind": "note", "page": page},
                headers={"User-Agent": "Mozilla/5.0"}, timeout=15,
            )
            if r.status_code != 200:
                break
            data = r.json().get("data", {})
            contents = data.get("contents", [])
            items += [(n.get("name", ""), n.get("key", "")) for n in contents]
            if data.get("isLastPage") or not contents:
                break
    except Exception as e:
        get_logger("post_logger").warning(f"note.com の公開済み記事確認に失敗: {e}（post_logのみで判定します）")
        return items
    _contents_cache[max_pages] = items
    return items


def fetch_published_sign_urls(marker: str, max_pages: int = 8, require_full: bool = False) -> dict:
    """fetch_published_signs と同じ判定で、{星座(en): 公開URL} を返す。

    require_full=True のときは全件一覧が取れなければ FullListingUnavailable を投げる
    （常設テーマは古い記事まで見ないと「未投稿」と誤判定して重複投稿するため）。
    """
    from src.utils.astrology_data import ZODIAC_SIGNS

    found = {}
    for title, key in _creator_contents(max_pages, require_full=require_full):
        if marker not in title:
            continue
        for s in ZODIAC_SIGNS:
            if s["name"] in title:
                found.setdefault(s["en"], f"https://note.com/{NOTE_USER_ID}/n/{key}")
                break
    return found


def give_up_draft_if_stuck(plog: "PostLogger", post_type: str, period: str, sign_en: str, label: str = "") -> bool:
    """下書きの公開失敗を数え、上限に達したらその下書きを捨てる。捨てたら True。"""
    from src.utils.logger import get_logger

    fails = plog.record_draft_failure(post_type, period, sign_en)
    if fails < DRAFT_FAILURE_LIMIT:
        return False
    plog.discard_draft(post_type, period, sign_en)
    get_logger("post_logger").warning(
        f"{label} 下書きの公開に{fails}回失敗 → この下書きは諦めて新規作成に切り替えます"
    )
    return True


def draft_live_after_wait(draft_url: str, wait_seconds: int = 30) -> str | None:
    """諦めた下書きが実は公開されていないか、少し待ってから確かめる。

    公開直後は404が返ることがあるため、すぐ新規作成すると二重投稿になる。
    """
    import re
    import time

    m = re.search(r"/notes/(n[a-f0-9]+)", draft_url or "")
    if not m:
        return None
    time.sleep(wait_seconds)
    return published_url_if_live(m.group(1))


def published_url_if_live(note_key: str) -> str | None:
    """記事キーが公開済みならその公開URLを返す。下書きのままなら None。

    公開直後は確認が404を返すことがあり、その記事を「未投稿」とみなして作り直すと
    同じ記事が増える。再投稿の前にこれで実態を確かめる。
    """
    import requests

    try:
        r = requests.get(
            f"https://note.com/{NOTE_USER_ID}/n/{note_key}",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
        )
        if r.status_code == 200:
            return f"https://note.com/{NOTE_USER_ID}/n/{note_key}"
    except Exception:
        pass
    return None


def fetch_published_titles(marker: str, max_pages: int = 3) -> list:
    """note.com 上で、タイトルに marker を含む公開記事のタイトル一覧を返す。"""
    import requests

    titles = []
    try:
        for page in range(1, max_pages + 1):
            r = requests.get(
                f"https://note.com/api/v2/creators/{NOTE_USER_ID}/contents",
                params={"kind": "note", "page": page},
                headers={"User-Agent": "Mozilla/5.0"}, timeout=15,
            )
            if r.status_code != 200:
                break
            data = r.json().get("data", {})
            contents = data.get("contents", [])
            titles += [n.get("name", "") for n in contents if marker in n.get("name", "")]
            if data.get("isLastPage") or not contents:
                break
    except Exception:
        pass
    return titles


def infer_published(url: str) -> bool:
    """URLが公開済み記事URLかどうか判定"""
    return bool(url and f"note.com/{NOTE_USER_ID}/n/" in url)


def period_for(post_type: str, target_date: date) -> str:
    """投稿タイプと日付からperiod文字列を生成"""
    if post_type == "daily":
        return target_date.isoformat()
    elif post_type == "weekly":
        # 当週の月曜日
        monday = target_date - __import__("datetime").timedelta(days=target_date.weekday())
        return monday.isoformat()
    elif post_type == "monthly":
        return target_date.strftime("%Y-%m")
    return target_date.isoformat()
