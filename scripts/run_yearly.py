"""
年明け最初の週（1/1〜1/7）に実行: noteに12星座の「◯年の運勢」年間鑑定を投稿する（各1,980円）。
GitHub Actions の yearly_note.yml から呼び出される。毎日実行し、未投稿の星座だけを投稿する。
重複投稿防止: note.com の公開済み記事 + output/post_log.json で今年の投稿状態を管理。
"""

import os
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

JST = timezone(timedelta(hours=9))

sys.path.insert(0, str(Path(__file__).parent.parent))

from dotenv import load_dotenv
load_dotenv()

from src.content import content_cache
from src.content.gemini_client import GeminiClient
from src.content.horoscope_generator import HoroscopeGenerator, generate_yearly_title
from src.publishers.note_publisher import NotePublisher
from src.publishers.image_generator import CoverImageGenerator
from src.publishers.post_logger import (
    PostLogger,
    fetch_published_signs,
    draft_live_after_wait,
    give_up_draft_if_stuck,
    infer_published,
)
from src.utils.astrology_data import ZODIAC_SIGNS
from src.utils.logger import get_logger

logger = get_logger("run_yearly")

POST_INTERVAL = 35
PRICE = 1980
POST_TYPE = "yearly"
HASHTAG_BASE = ["今年の運勢", "年間占い", "占い", "星座占い"]


def target_year(today) -> int:
    """年末に走った場合は翌年分、年明けは今年分を対象にする"""
    return today.year + 1 if today.month == 12 else today.year


def main():
    today = datetime.now(JST).date()
    year = target_year(today)
    period = str(year)
    marker = f"{year}年の運勢占い"

    logger.info(f"=== 年間鑑定note投稿開始: {year}年 ===")

    Path("output/images").mkdir(parents=True, exist_ok=True)

    gemini = GeminiClient()
    generator = HoroscopeGenerator(gemini)
    note = NotePublisher()
    img_gen = CoverImageGenerator()
    plog = PostLogger()

    success_count = 0
    fail_count = 0
    first_url = None

    already_on_note = fetch_published_signs(marker)
    if already_on_note:
        logger.info(f"note.comで公開済みの星座: {len(already_on_note)}件")

    for i, sign in enumerate(ZODIAC_SIGNS):
        sign_en = sign["en"]
        hashtags = [sign["name"], f"{year}年の運勢"] + HASHTAG_BASE[:3]

        # ── 重複チェック ──
        if plog.is_published(POST_TYPE, period, sign_en) or sign_en in already_on_note:
            logger.info(f"[{i+1}/12] {sign['name']} → 既に公開済みのためスキップ")
            if first_url is None:
                from src.publishers.post_logger import LOG_FILE
                import json
                try:
                    data = json.loads(LOG_FILE.read_text(encoding="utf-8"))
                    key = f"{POST_TYPE}_{period}_{sign_en}"
                    first_url = data.get(key, {}).get("published_url")
                except Exception:
                    pass
            success_count += 1
            continue

        # ── 下書き復旧チェック ──
        draft_url = plog.get_draft_url(POST_TYPE, period, sign_en)
        if draft_url:
            logger.info(f"[{i+1}/12] {sign['name']} → 下書き発見、公開フローを実行: {draft_url}")
            gave_up = False
            try:
                price = plog.get_price(POST_TYPE, period, sign_en) or PRICE
                url = note.publish_existing_draft(draft_url, price=price, hashtags=hashtags)
                if infer_published(url):
                    plog.record_published(POST_TYPE, period, sign_en, url)
                    logger.info(f"[{i+1}/12] {sign['name']} 下書きから公開完了: {url}")
                    success_count += 1
                    if first_url is None:
                        first_url = url
                else:
                    logger.warning(f"[{i+1}/12] {sign['name']} 公開未確認: {url}")
                    gave_up = give_up_draft_if_stuck(plog, POST_TYPE, period, sign_en, sign["name"])
                    if not gave_up:
                        fail_count += 1
            except Exception as e:
                logger.error(f"[{i+1}/12] {sign['name']} 下書き公開失敗: {e}")
                gave_up = give_up_draft_if_stuck(plog, POST_TYPE, period, sign_en, sign["name"])
                if not gave_up:
                    fail_count += 1

            # 下書きを諦めたら、次の実行を待たずにこの場で新規作成へ進む
            live = draft_live_after_wait(draft_url) if gave_up else None
            if live:
                plog.record_published(POST_TYPE, period, sign_en, live)
                success_count += 1
            if not gave_up or live:
                if i < len(ZODIAC_SIGNS) - 1:
                    time.sleep(POST_INTERVAL)
                continue
            logger.info(f"[{i+1}/12] {sign['name']} 下書きを諦め、この場で新規作成に切り替えます")

        # ── 新規投稿（生成済みキャッシュがあれば再生成せずquotaを節約）──
        try:
            logger.info(f"[{i+1}/12] {sign['name']} 処理開始...")

            cached = content_cache.load(POST_TYPE, period, sign_en)
            if cached:
                teaser, paid, title = cached["teaser"], cached["paid"], cached["title"]
            else:
                teaser, paid = generator.generate_yearly(sign, year)
                title = generate_yearly_title(sign, year)
                content_cache.save(POST_TYPE, period, sign_en, teaser=teaser, paid=paid, title=title)

            img_path = f"output/images/yearly_{sign_en}_{year}.png"
            img_gen.generate_yearly(sign, year, img_path)
            logger.info(f"  note投稿中: {title}")

            url = note.publish_article(
                title=title,
                teaser_content=teaser,
                paid_content=paid,
                price=PRICE,
                cover_image_path=img_path,
                hashtags=hashtags,
            )

            if infer_published(url):
                plog.record_published(POST_TYPE, period, sign_en, url)
                logger.info(f"[{i+1}/12] {sign['name']} 公開完了: {url}")
                success_count += 1
                if first_url is None:
                    first_url = url
            else:
                plog.record_draft(POST_TYPE, period, sign_en, url, title=title, price=PRICE)
                logger.warning(f"[{i+1}/12] {sign['name']} 下書き状態で保存: {url}")
                fail_count += 1

        except Exception as e:
            logger.error(f"[{i+1}/12] {sign['name']} 失敗: {e}")
            fail_count += 1

        if i < len(ZODIAC_SIGNS) - 1:
            logger.info(f"  {POST_INTERVAL}秒待機中...")
            time.sleep(POST_INTERVAL)

    logger.info(f"=== 年間鑑定note投稿完了: 成功{success_count}件 / 失敗{fail_count}件 ===")

    # 1件でも未投稿があれば失敗扱いにし、ワークフローの再試行・バックアップcronで残りを埋める
    # （公開済みの星座は note.com / post_log で判定してスキップされる）
    if fail_count > 0:
        logger.error(f"未投稿: {fail_count}件 → ワークフローが再試行します")
        sys.exit(1)


if __name__ == "__main__":
    main()
