"""Offline regression checks for Naver queue segregation and safe source filtering."""
from datetime import datetime, timedelta, timezone
import os
import unittest
from copy import deepcopy
from unittest.mock import patch

from gh_only.naver_blog_jirum import (
    ingest, validate_state, source_fresh, validate_naver_link_subid,
    naver_title, archive_stale_claim, NAVER_TITLE_MAX_UTF16_UNITS,
    NaverStateConflict, scan, scan_with_source_wait, claim_before_publish, checkpoint_published,
    publish_batch, expire_unclaimed_before_next, wait_for_batch_checkpoint,
    apply_official_api_link, make_article, publish_one,
    _photo_unavailable_before_submit, NaverPreSubmitPhotoUnavailable,
    checkpoint_pre_submit_photo_unavailable,
    checkpoint_pre_submit_title_failure, NaverPreSubmitTitleDeferred,
)


def state():
    return {
        "schema": "naver-blog-jirum-fifo-v1",
        "last_scanned_id": 95495, "pending": [], "published": {},
        "skipped": {}, "in_flight": None,
    }


def deal(source_id, *, price=11900, minutes=10, kind="coupang_shortlink"):
    posted = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    return {
        "source_message_id": source_id, "source_post_url": f"https://t.me/jirum/{source_id}",
        "original_purchase_url": "https://link.coupang.com/a/example",
        "source_text": "샘플 가격 11,900원", "title": "샘플",
        "sale_price_krw": price, "url_kind": kind, "posted_at_utc": posted,
    }


from gh_only.naver_blog_deal_publisher import (
    NaverPreSubmitTitleError, NaverPreSubmitEditorAccessError,
    open_editor_before_submit,
)


class ConflictStore:
    """Simulates a second workflow advancing the GitHub branch head."""
    def __init__(self, initial=None, conflicts=1):
        self.current = deepcopy(initial if initial is not None else state())
        self.conflicts = conflicts
        self.write_count = 0
        self.read_count = 0

    def read(self):
        self.read_count += 1
        return deepcopy(self.current), f"sha-{self.read_count}"

    def write(self, next_state, sha, message):
        self.write_count += 1
        if self.write_count <= self.conflicts:
            # The OTHER workflow updated state independently. A fresh
            # read/recompute must preserve this new entry.
            self.current["published"]["95490"] = {
                "url": "https://blog.naver.com/mw5114/1",
                "at": "2026-11-10T00:00:00Z",
            }
            raise NaverStateConflict("NAVER_STATE_KNOWN_409_REBASE")
        self.current = deepcopy(next_state)


class NaverQueueTests(unittest.TestCase):
    def test_naver_batch_skips_repriced_same_option_and_keeps_next_option(self):
        s = state()
        ingest(s, [deal(95496, price=20000), deal(95497, price=10000), deal(95498, price=9000)])
        store = ConflictStore(initial=s, conflicts=0)
        sent = []
        def prepare(current):
            row = current.read()[0]["pending"][0]
            mid = row["id"]
            return {"source_id": mid, "product_id": "100",
                    "item_id": "201" if mid == 95498 else "200",
                    "vendor_item_id": str(mid), "sale_price_krw": row["sale_price_krw"],
                    "unissued_link": False}
        def submit(article, *args, **kwargs):
            sent.append(article["source_id"])
            return f"https://blog.naver.com/mw5114/{224472000000 + article['source_id']}"
        with patch("gh_only.naver_blog_jirum.prepare_next", side_effect=prepare), \
             patch("gh_only.naver_blog_deal_publisher.submit_one", side_effect=submit), \
             patch("gh_only.naver_daily_quota.can_publish", return_value=True), \
             patch("gh_only.naver_blog_jirum.time.sleep"):
            self.assertEqual(publish_batch(store), 0)
        self.assertEqual(sent, [95496, 95498])
        self.assertEqual(store.current["published"]["95496"]["product_id"], "100")
        self.assertEqual(store.current["published"]["95496"]["item_id"], "200")
        self.assertEqual(store.current["skipped"]["95497"]["reason"], "DUPLICATE_PRODUCT_WITHIN_6H")
        self.assertEqual(store.current["skipped"]["95497"]["previous_source_id"], "95496")
        self.assertEqual(store.current["pending"], [])
        self.assertIsNone(store.current["in_flight"])

    def test_naver_previous_run_cooldown_and_six_hour_expiry(self):
        identity = {"product_id": "100", "item_id": "200"}
        for hours, duplicate in ((5, True), (6, False), (7, False)):
            with self.subTest(hours=hours):
                s = state()
                s["published"]["95490"] = {**identity, "url": "https://blog.naver.com/mw5114/1",
                    "at": (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()}
                ingest(s, [deal(95496, price=12345)])
                store = ConflictStore(initial=s, conflicts=0)
                self.assertIs(claim_before_publish(store, 95496, article=identity), duplicate)
                self.assertEqual("95496" in store.current["skipped"], duplicate)
                self.assertEqual(store.current["in_flight"] is None, duplicate)

    def test_naver_history_archive_keeps_uncertain_and_recent_and_cursor(self):
        from gh_only.jirum_manual_queue import plan_fifo_archive
        s = state()
        s["last_scanned_id"] = 98000
        old = "2020-01-01T00:00:00+00:00"
        s["published"] = {"96000": {"url": "https://blog.naver.com/mw5114/1", "at": old},
                          "97999": {"url": "https://blog.naver.com/mw5114/2", "at": old}}
        s["skipped"] = {"96001": {"reason": "PRICE_NOT_FOUND", "at": old},
                        "96002": {"reason": "PUBLISH_OUTCOME_UNCONFIRMED_NO_AUTORETRY", "at": old}}
        compact, archive = plan_fifo_archive(s, trigger_bytes=0)
        validate_state(compact)
        self.assertEqual(archive["records"]["published"]["96000"], s["published"]["96000"])
        self.assertEqual(archive["records"]["skipped"]["96001"], s["skipped"]["96001"])
        self.assertIn("97999", compact["published"])
        self.assertIn("96002", compact["skipped"])
        self.assertEqual(compact["last_scanned_id"], 98000)
        self.assertEqual(ingest(compact, [deal(96000)]), (0, 0))

    def test_editor_denial_defers_without_losing_fifo_and_next_run_recovers(self):
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        with (patch.dict(os.environ, {"GITHUB_RUN_ID": "editor-run-1"}),
              patch("gh_only.naver_blog_jirum.prepare_next",
                    return_value={"source_id": 95496, "unissued_link": False}),
              patch("gh_only.naver_blog_deal_publisher.submit_one",
                    side_effect=NaverPreSubmitEditorAccessError(403)) as submit):
            self.assertEqual(publish_batch(store), 0)
            submit.assert_called_once()
        self.assertIsNone(store.current["in_flight"])
        self.assertEqual([x["id"] for x in store.current["pending"]], [95496, 95497])
        self.assertEqual(store.current["pending"][0]["last_editor_access_failure"]["http_status"], 403)
        self.assertFalse(store.current["pending"][0]["last_editor_access_failure"]["submit_attempted"])
        self.assertEqual(store.current["skipped"], {})
        url = "https://blog.naver.com/mw5114/224485999999"
        with (patch.dict(os.environ, {"GITHUB_RUN_ID": "editor-run-2"}),
              patch("gh_only.naver_blog_jirum.prepare_next",
                    return_value={"source_id": 95496, "unissued_link": False}),
              patch("gh_only.naver_blog_deal_publisher.submit_one", return_value=url) as submit):
            self.assertEqual(publish_batch(store, max_posts=1), 0)
            submit.assert_called_once()
        self.assertEqual(store.current["published"]["95496"]["url"], url)
        self.assertEqual([x["id"] for x in store.current["pending"]], [95497])

    def test_editor_navigation_only_retries_transient_http(self):
        from unittest.mock import Mock
        # Offline test runners intentionally do not install Playwright.
        # Inject the timeout type while production uses Playwright's type.
        for status in (401, 403, 429, 404):
            with self.subTest(status=status):
                page = Mock()
                page.goto.return_value.status = status
                with self.assertRaises(NaverPreSubmitEditorAccessError) as cm:
                    open_editor_before_submit(page, timeout_error=TimeoutError)
                self.assertEqual(cm.exception.status, status)
                page.goto.assert_called_once()
                page.wait_for_timeout.assert_not_called()
        for first in (Mock(status=503), None, TimeoutError("navigation")):
            page = Mock()
            frame = Mock()
            frame.locator.return_value.count.return_value = 1
            page.frames = [frame]
            page.goto.side_effect = [first, Mock(status=200)]
            open_editor_before_submit(page, timeout_error=TimeoutError)
            self.assertEqual(page.goto.call_count, 2)
            self.assertEqual([c.args[0] for c in page.wait_for_timeout.call_args_list], [7000, 500])
        page = Mock()
        page.goto.return_value.status = 503
        with self.assertRaises(NaverPreSubmitEditorAccessError):
            open_editor_before_submit(page, timeout_error=TimeoutError)
        self.assertEqual(page.goto.call_count, 2)

    def test_editor_access_release_rejects_foreign_claim(self):
        from gh_only.naver_blog_jirum import checkpoint_pre_submit_editor_access
        s = state()
        ingest(s, [deal(95496)])
        s["in_flight"] = {"id": 95496, "status": "REVIEW_REQUIRED",
                          "run_id": "foreign", "at": datetime.now(timezone.utc).isoformat()}
        store = ConflictStore(initial=s, conflicts=0)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "ours"}):
            with self.assertRaisesRegex(RuntimeError, "CLAIM_CHANGED"):
                checkpoint_pre_submit_editor_access(store, 95496, 403)
        self.assertEqual(store.write_count, 0)

    def test_editor_access_release_rebases_known_conflict(self):
        from gh_only.naver_blog_jirum import checkpoint_pre_submit_editor_access
        s = state()
        ingest(s, [deal(95496)])
        s["in_flight"] = {"id": 95496, "status": "REVIEW_REQUIRED",
                          "run_id": "ours", "at": datetime.now(timezone.utc).isoformat()}
        store = ConflictStore(initial=s, conflicts=1)
        with (patch.dict(os.environ, {"GITHUB_RUN_ID": "ours"}),
              patch("gh_only.naver_blog_jirum.time.sleep")):
            checkpoint_pre_submit_editor_access(store, 95496, 503)
        self.assertEqual(store.write_count, 2)
        self.assertIsNone(store.current["in_flight"])
        self.assertIn("95490", store.current["published"])

    def test_pre_submit_title_failure_deferred_then_recovers(self):
        s = state()
        ingest(s, [deal(95496)])
        store = ConflictStore(initial=s, conflicts=0)
        def prepared(_store):
            item, _ = _store.read()
            return {"source_id": item["pending"][0]["id"], "unissued_link": False}
        url = "https://blog.naver.com/mw5114/224485999999"
        with (patch.dict(os.environ, {"GITHUB_RUN_ID": "first-title-run"}),
              patch("gh_only.naver_blog_jirum.prepare_next", side_effect=prepared),
              patch("gh_only.naver_blog_deal_publisher.submit_one",
                    side_effect=NaverPreSubmitTitleError("NAVER_TITLE_NOT_APPLIED")) as submit):
            self.assertEqual(publish_batch(store, max_posts=1), 0)
            submit.assert_called_once()
        self.assertEqual(store.current["pending"][0]["title_prepare_failure_count"], 1)
        self.assertNotIn("95496", store.current["skipped"])
        self.assertIsNone(store.current["in_flight"])
        with (patch.dict(os.environ, {"GITHUB_RUN_ID": "second-title-run"}),
              patch("gh_only.naver_blog_jirum.prepare_next", side_effect=prepared),
              patch("gh_only.naver_blog_deal_publisher.submit_one",
                    return_value=url) as submit):
            self.assertEqual(publish_batch(store, max_posts=1), 0)
            submit.assert_called_once()
        self.assertEqual(store.current["published"]["95496"]["url"], url)
        self.assertEqual(store.current["pending"], [])
        self.assertIsNone(store.current["in_flight"])

    def test_second_title_failure_skips_only_bad_item(self):
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        def prepared(_store):
            item, _ = _store.read()
            return {"source_id": item["pending"][0]["id"], "unissued_link": False}
        with (patch.dict(os.environ, {"GITHUB_RUN_ID": "title-run-1"}),
              patch("gh_only.naver_blog_jirum.prepare_next", side_effect=prepared),
              patch("gh_only.naver_blog_deal_publisher.submit_one",
                    side_effect=NaverPreSubmitTitleError("NAVER_TITLE_NOT_APPLIED"))):
            self.assertEqual(publish_batch(store, max_posts=1), 0)
        url = "https://blog.naver.com/mw5114/224485999998"
        with (patch.dict(os.environ, {"GITHUB_RUN_ID": "title-run-2"}),
              patch("gh_only.naver_blog_jirum.prepare_next", side_effect=prepared),
              patch("gh_only.naver_blog_jirum.time.sleep"),
              patch("gh_only.naver_blog_deal_publisher.submit_one",
                    side_effect=[NaverPreSubmitTitleError("NAVER_TITLE_NOT_APPLIED"),
                                 url]) as submit):
            self.assertEqual(publish_batch(store, max_posts=2), 0)
            self.assertEqual(submit.call_count, 2)
        self.assertEqual(store.current["skipped"]["95496"]["reason"],
                         "DEFINITE_PRE_SUBMIT_TITLE_REJECTED_NO_POST")
        self.assertEqual(store.current["published"]["95497"]["url"], url)
        self.assertEqual(store.current["pending"], [])
        self.assertIsNone(store.current["in_flight"])

    def test_title_deferral_rejects_foreign_claim_without_write(self):
        s = state()
        ingest(s, [deal(95496)])
        s["in_flight"] = {
            "id": 95496, "status": "REVIEW_REQUIRED",
            "run_id": "another-run", "at": datetime.now(timezone.utc).isoformat(),
        }
        store = ConflictStore(initial=s, conflicts=0)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "our-run"}):
            with self.assertRaisesRegex(RuntimeError, "CLAIM_CHANGED"):
                checkpoint_pre_submit_title_failure(store, 95496)
        self.assertEqual(store.write_count, 0)
        self.assertIsNotNone(store.current["in_flight"])

    def test_unknown_publisher_error_preserves_review_claim(self):
        s = state()
        ingest(s, [deal(95496)])
        store = ConflictStore(initial=s, conflicts=0)
        with (patch.dict(os.environ, {"GITHUB_RUN_ID": "unknown-post-run"}),
              patch("gh_only.naver_blog_jirum.prepare_next",
                    return_value={"source_id": 95496, "unissued_link": False}),
              patch("gh_only.naver_blog_deal_publisher.submit_one",
                    side_effect=RuntimeError("SUBMISSION_UNCERTAIN_DO_NOT_RETRY"))):
            with self.assertRaisesRegex(RuntimeError, "SUBMISSION_UNCERTAIN"):
                publish_batch(store, max_posts=1)
        self.assertEqual(store.current["in_flight"]["id"], 95496)
        self.assertEqual(store.current["pending"][0]["id"], 95496)
        self.assertNotIn("95496", store.current["skipped"])

    def test_draft_missing_photo_is_precisely_classified_pre_submit(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as td:
            folder = Path(td)
            row = {
                "source_message_id": 96223,
                "product_identity": {
                    "status": "EXACT_ITEM_IDENTIFIED",
                    "product_id": "9378826778",
                    "item_id": "28420179798",
                },
                "image_metadata_status": "LOWCHART_IMAGE_PAGE_REQUEST_ERROR",
                "photo": {"status": "PHOTO_EVIDENCE_UNAVAILABLE",
                          "saved_name": None},
                "photo_provider_attempts": [
                    {"provider": "fallcent_search",
                     "status": "FALLCENT_NO_MATCHING_IMAGE"},
                    {"provider": "naver_web",
                     "status": "NAVER_SEARCH_REQUEST_FAILED"},
                ],
            }
            (folder / "drafts.json").write_text(
                json.dumps({"drafts": [row]}), encoding="utf-8")
            self.assertTrue(_photo_unavailable_before_submit(folder, 96223))
            self.assertFalse(_photo_unavailable_before_submit(folder, 96224))
            row["photo"]["status"] = "IMAGE_SAVED"
            (folder / "drafts.json").write_text(
                json.dumps({"drafts": [row]}), encoding="utf-8")
            self.assertFalse(_photo_unavailable_before_submit(folder, 96223))

    def test_exact_lowchart_metadata_but_missing_cdn_photo_uses_safe_retry(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        source = deal(97311)
        source["source_message_id"] = 97311
        row = {
            "source_message_id": 97311,
            "product_identity": {"status": "EXACT_ITEM_IDENTIFIED",
                                 "product_id": "8312005887", "item_id": "24263309563"},
            "image_metadata_status": "LOWCHART_EXACT_ITEM_IMAGE",
            "image_http_status": 200,
            "image_source": "lowchart_exact_item_public_page",
            "image_product_match": True,
            "image_exact_item_page_verified": True,
            "lowchart_title_verified": True,
            "photo": {"status": "PHOTO_EVIDENCE_UNAVAILABLE", "saved_name": None},
            "photo_provider_attempts": [],
        }
        with TemporaryDirectory() as td, \
             patch("gh_only.naver_blog_jirum.enrich_deal", return_value=row), \
             patch("gh_only.naver_blog_jirum.old.validate_draft",
                   side_effect=RuntimeError("POST_EVIDENCE_NOT_READY")), \
             patch("gh_only.naver_blog_jirum.apply_official_api_link") as link:
            folder = Path(td)
            with self.assertRaises(NaverPreSubmitPhotoUnavailable) as cm:
                make_article(source, folder, tag="AF9668915")
            self.assertEqual(cm.exception.source_id, 97311)
            link.assert_not_called()
            # A metadata identity mismatch or a saved image must not be
            # mistaken for a recoverable missing-file condition.
            for key, invalid in (("image_product_match", False),
                                 ("image_exact_item_page_verified", False),
                                 ("lowchart_title_verified", False),
                                 ("image_http_status", 403)):
                bad = {**row, key: invalid}
                (folder / "drafts.json").write_text(
                    json.dumps({"drafts": [bad]}), encoding="utf-8")
                self.assertFalse(_photo_unavailable_before_submit(folder, 97311))
            bad = {**row, "photo": {"status": "IMAGE_SAVED", "saved_name": "x.jpg"}}
            (folder / "drafts.json").write_text(
                json.dumps({"drafts": [bad]}), encoding="utf-8")
            self.assertFalse(_photo_unavailable_before_submit(folder, 97311))

    def test_only_missing_photo_pre_submit_becomes_safe_retryable_exception(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        source = deal(96223)
        source["source_message_id"] = 96223
        row = {
            "source_message_id": 96223,
            "product_identity": {
                "status": "EXACT_ITEM_IDENTIFIED",
                "product_id": "9378826778",
                "item_id": "28420179798",
            },
            "image_metadata_status": "LOWCHART_IMAGE_PAGE_REQUEST_ERROR",
            "photo": {"status": "PHOTO_EVIDENCE_UNAVAILABLE",
                      "saved_name": None},
            "photo_provider_attempts": [{"provider": "naver_web",
                                          "status": "NAVER_SEARCH_REQUEST_FAILED"}],
        }
        with TemporaryDirectory() as td, \
             patch("gh_only.naver_blog_jirum.enrich_deal", return_value=row), \
             patch("gh_only.naver_blog_jirum.old.validate_draft",
                   side_effect=RuntimeError("POST_EVIDENCE_NOT_READY")):
            with self.assertRaises(NaverPreSubmitPhotoUnavailable) as cm:
                make_article(source, Path(td), tag="AF9668915")
            self.assertEqual(cm.exception.source_id, 96223)
        # An unrelated safety failure must still be fatal, not ignored.
        with TemporaryDirectory() as td, \
             patch("gh_only.naver_blog_jirum.enrich_deal", return_value=row), \
             patch("gh_only.naver_blog_jirum.old.validate_draft",
                   side_effect=RuntimeError("WRONG_SKU_VALIDATION_FAILED")):
            with self.assertRaisesRegex(RuntimeError, "WRONG_SKU_VALIDATION_FAILED"):
                make_article(source, Path(td), tag="AF9668915")

    def test_item_expiring_during_photo_prep_is_safely_archived(self):
        s = state()
        ingest(s, [deal(95496, minutes=10), deal(95497, minutes=5)])
        store = ConflictStore(initial=s, conflicts=0)
        def expire_then_raise(_store, *, with_receipt=False):
            store.current["pending"][0]["posted_at_utc"] = (
                datetime.now(timezone.utc) - timedelta(minutes=90)
            ).isoformat()
            raise RuntimeError("NAVER_OLDEST_POST_EXPIRED_RESCAN")
        with (patch("gh_only.naver_blog_jirum.publish_one",
                    side_effect=expire_then_raise) as publish,
              patch("gh_only.naver_blog_jirum.claim_before_publish") as claim):
            self.assertEqual(publish_batch(store, max_posts=1), 0)
        self.assertEqual(publish.call_count, 1)
        claim.assert_not_called()
        self.assertIsNone(store.current["in_flight"])
        self.assertEqual(store.current["pending"][0]["id"], 95497)
        self.assertEqual(store.current["skipped"]["95496"]["reason"],
                         "STALE_OR_UNKNOWN_TIMESTAMP")
        self.assertNotIn("95496", store.current["published"])

    def test_non_expiry_pre_submit_error_still_fails_closed(self):
        s = state()
        ingest(s, [deal(95496, minutes=10)])
        store = ConflictStore(initial=s, conflicts=0)
        with patch("gh_only.naver_blog_jirum.publish_one",
                   side_effect=RuntimeError("UNVERIFIED_ITEM_IDENTITY")):
            with self.assertRaisesRegex(RuntimeError, "UNVERIFIED_ITEM_IDENTITY"):
                publish_batch(store, max_posts=1)
        self.assertEqual(store.current["pending"][0]["id"], 95496)
        self.assertNotIn("95496", store.current["published"])
        self.assertIsNone(store.current["in_flight"])

    def test_two_failed_runs_defer_then_archive_without_ever_claiming(self):
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        exc = NaverPreSubmitPhotoUnavailable(95496)
        with patch("gh_only.naver_blog_jirum.publish_one",
                   side_effect=exc), \
             patch("gh_only.naver_blog_jirum.claim_before_publish") as claim:
            self.assertEqual(publish_batch(store, max_posts=1), 0)
            self.assertEqual(store.current["pending"][0]["id"], 95496)
            self.assertEqual(
                store.current["pending"][0]["photo_prepare_failure_count"], 1)
            self.assertNotIn("95496", store.current["skipped"])
            self.assertIsNone(store.current["in_flight"])
            # Next separate Oracle run also gets no verified image.
            self.assertEqual(publish_batch(store, max_posts=1), 0)
        claim.assert_not_called()
        self.assertNotIn("95496", store.current["published"])
        self.assertEqual(
            store.current["skipped"]["95496"]["reason"],
            "NO_VERIFIED_PHOTO_AFTER_TWO_PRE_SUBMIT_RUNS")
        self.assertEqual([x["id"] for x in store.current["pending"]], [95497])
        self.assertIsNone(store.current["in_flight"])

    def test_pre_submit_photo_deferral_rebases_known_409_without_reposting(self):
        s = state()
        ingest(s, [deal(95496)])
        store = ConflictStore(initial=s, conflicts=1)
        with patch("gh_only.naver_blog_jirum.time.sleep"):
            self.assertEqual(
                checkpoint_pre_submit_photo_unavailable(store, 95496),
                "DEFERRED")
        self.assertEqual(store.write_count, 2)
        self.assertEqual(store.current["pending"][0]["photo_prepare_failure_count"], 1)
        self.assertIsNone(store.current["in_flight"])
        self.assertNotIn("95496", store.current["published"])

    def test_pre_submit_photo_never_excuses_inflight_claim_or_wrong_source(self):
        s = state()
        ingest(s, [deal(95496)])
        store = ConflictStore(initial=s, conflicts=0)
        with self.assertRaisesRegex(RuntimeError, "STATE_CHANGED"):
            checkpoint_pre_submit_photo_unavailable(store, 95497)
        store.current["in_flight"] = {
            "id": 95496, "status": "REVIEW_REQUIRED",
            "run_id": "test", "at": datetime.now(timezone.utc).isoformat()
        }
        with self.assertRaisesRegex(RuntimeError, "STATE_CHANGED"):
            checkpoint_pre_submit_photo_unavailable(store, 95496)
        self.assertEqual(store.write_count, 0)

    def test_publisher_retries_photo_only_before_claim_once(self):
        source_id = 95496
        article = {
            "source_id": source_id,
            "title": "[쿠팡🔥핫딜] 샘플",
            "image": object(), "link": "https://link.coupang.com/a/AbcDEF1",
            "unissued_link": False,
        }
        store = ConflictStore(conflicts=0)
        with patch("gh_only.naver_blog_jirum.prepare_next",
                   side_effect=[NaverPreSubmitPhotoUnavailable(source_id),
                                article]) as prepare, \
             patch("gh_only.naver_blog_jirum.time.sleep") as sleep, \
             patch("gh_only.naver_blog_jirum.claim_before_publish") as claim, \
             patch("gh_only.naver_blog_jirum.checkpoint_published") as saved, \
             patch("gh_only.naver_blog_deal_publisher.submit_one",
                   return_value="https://blog.naver.com/mw5114/224477999999") as submit:
            receipt = publish_one(store, with_receipt=True)
        self.assertEqual(prepare.call_count, 2)
        sleep.assert_called_once_with(7)
        claim.assert_called_once_with(store, source_id, article=article)
        submit.assert_called_once()
        saved.assert_called_once()
        self.assertEqual(receipt["source_id"], source_id)

    def test_oracle_public_lag_retries_until_exact_source_visible(self):
        # 2026-11-15 real case: 96111 arrived in Telegram's public HTML
        # 42 seconds after its event; Naver initially saw only 96110.
        replies = iter((
            {"ready": False, "last_scanned_id": 96110, "pending": 0},
            {"ready": False, "last_scanned_id": 96110, "pending": 0},
            {"ready": True, "last_scanned_id": 96111, "pending": 1},
        ))
        checks, sleeps = [], []
        def fake_scan(store):
            checks.append(store)
            return next(replies)
        result = scan_with_source_wait(
            "fake-store", 96111, scanner=fake_scan, sleeper=sleeps.append)
        self.assertEqual(result["last_scanned_id"], 96111)
        self.assertTrue(result["ready"])
        self.assertEqual(checks, ["fake-store"] * 3)
        self.assertEqual(sleeps, [20, 20])

    def test_backup_scan_without_source_id_never_waits(self):
        seen, sleeps = [], []
        result = scan_with_source_wait(
            "fake-store", 0,
            scanner=lambda store: (seen.append(store) or
                                   {"ready": False, "last_scanned_id": 96110}),
            sleeper=sleeps.append,
        )
        self.assertFalse(result["ready"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(sleeps, [])

    def test_public_lag_exhausted_does_not_advance_cursor_or_publish(self):
        checks, sleeps = [], []
        def no_new_post(store):
            checks.append(store)
            return {"ready": False, "pending": 0, "last_scanned_id": 96110}
        result = scan_with_source_wait(
            "fake-store", 96111, scanner=no_new_post, sleeper=sleeps.append)
        self.assertEqual(len(checks), 4)
        self.assertEqual(sleeps, [20, 20, 20])
        self.assertEqual(result["last_scanned_id"], 96110)
        self.assertFalse(result["ready"])

    def test_review_or_seen_source_stops_waiting_without_duplicates(self):
        checks, sleeps = [], []
        result = scan_with_source_wait(
            "fake-store", 96111,
            scanner=lambda store: (checks.append(store) or
                                   {"ready": False, "review": True}),
            sleeper=sleeps.append)
        self.assertEqual(len(checks), 1)
        self.assertTrue(result["review"])
        self.assertEqual(sleeps, [])
        result = scan_with_source_wait(
            "fake-store", 96111,
            scanner=lambda store: {"ready": False, "last_scanned_id": 96111},
            sleeper=sleeps.append)
        self.assertFalse(result["ready"])
        self.assertEqual(sleeps, [])

    def test_bad_expected_source_ids_fail_closed(self):
        for expected in (-1, True, "96111", 2**31):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                scan_with_source_wait("fake-store", expected, scanner=lambda s: None)

    def test_ready_backlog_does_not_wait_for_newer_oracle_event(self):
        ready = {"ready": True, "last_scanned_id": 96110, "pending": 1}
        with patch("gh_only.naver_blog_jirum.time.sleep") as sleep:
            result = scan_with_source_wait("fake-store", 96111, scanner=lambda _: ready)
        self.assertEqual(result, ready)
        sleep.assert_not_called()

    def test_batch_rescans_once_to_catch_new_arrival_after_verified_post(self):
        s = state()
        ingest(s, [deal(95496, minutes=5)])
        store = ConflictStore(initial=s, conflicts=0)
        order = []
        def confirmed_publish(current, *, with_receipt=False):
            row, _ = current.read()
            mid = row["pending"][0]["id"]
            url = f"https://blog.naver.com/mw5114/{224472000000 + mid}"
            claim_before_publish(current, mid)
            checkpoint_published(current, mid, url)
            order.append(mid)
            return {"source_id": mid, "url": url}
        def new_arrival(current):
            row, sha = current.read()
            self.assertIn("95496", row["published"])
            ingest(row, [deal(95497, minutes=5)])
            current.write(row, sha, "test new arrival")
            return {"ready": True}
        with patch("gh_only.naver_blog_jirum.publish_one", side_effect=confirmed_publish), patch("gh_only.naver_blog_jirum.time.sleep") as sleep, patch("gh_only.naver_blog_jirum.scan", side_effect=new_arrival) as rescan:
            self.assertEqual(publish_batch(store, rescan=rescan), 0)
        self.assertEqual(order, [95496, 95497])
        rescan.assert_called_once_with(store)
        sleep.assert_called_once()
        self.assertEqual(store.current["pending"], [])
        self.assertIsNone(store.current["in_flight"])

    def test_batch_oldest_first_max_six_with_gap(self):
        s = state()
        ingest(s, [deal(mid, minutes=5) for mid in range(95496, 95503)])
        store = ConflictStore(initial=s, conflicts=0)
        order = []
        def confirmed_publish(current, *, with_receipt=False):
            row, _ = current.read()
            mid = row["pending"][0]["id"]
            url = f"https://blog.naver.com/mw5114/{224472000000 + mid}"
            claim_before_publish(current, mid)
            checkpoint_published(current, mid, url)
            order.append(mid)
            return {"source_id": mid, "url": url}
        with patch("gh_only.naver_blog_jirum.publish_one",
                   side_effect=confirmed_publish) as publish, patch(
                "gh_only.naver_blog_jirum.time.sleep") as sleep:
            self.assertEqual(publish_batch(store), 0)
        self.assertEqual(order, [95496, 95497, 95498, 95499, 95500, 95501])
        self.assertEqual([r["id"] for r in store.current["pending"]], [95502])
        self.assertEqual(publish.call_count, 6)
        self.assertEqual(sleep.call_count, 5)
        self.assertIsNone(store.current["in_flight"])

    def test_batch_skips_expired_oldest_and_posts_next(self):
        s = state()
        earlier = datetime.now(timezone.utc) - timedelta(minutes=2)
        ingest(s, [deal(95496, minutes=61), deal(95497, minutes=5)],
               reference=earlier)
        store = ConflictStore(initial=s, conflicts=0)
        order = []
        def confirmed_publish(current, *, with_receipt=False):
            row, _ = current.read()
            mid = row["pending"][0]["id"]
            order.append(mid)
            url = "https://blog.naver.com/mw5114/224472999999"
            claim_before_publish(current, mid)
            checkpoint_published(current, mid, url)
            return {"source_id": mid, "url": url}
        with patch("gh_only.naver_blog_jirum.publish_one",
                   side_effect=confirmed_publish), patch(
                "gh_only.naver_blog_jirum.time.sleep"):
            self.assertEqual(publish_batch(store), 0)
        self.assertEqual(order, [95497])
        self.assertEqual(store.current["skipped"]["95496"]["reason"],
                         "STALE_OR_UNKNOWN_TIMESTAMP")
        self.assertEqual(store.current["pending"], [])

    def test_batch_uncertain_submit_halts_without_replay(self):
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        def uncertain(current, *, with_receipt=False):
            claim_before_publish(current, 95496)
            raise RuntimeError("SUBMISSION_UNCERTAIN_DO_NOT_RETRY")
        with patch("gh_only.naver_blog_jirum.publish_one",
                   side_effect=uncertain) as publish:
            with self.assertRaisesRegex(RuntimeError,
                                        "SUBMISSION_UNCERTAIN_DO_NOT_RETRY"):
                publish_batch(store)
        self.assertEqual(publish.call_count, 1)
        self.assertEqual(store.current["in_flight"]["id"], 95496)
        self.assertEqual([r["id"] for r in store.current["pending"]],
                         [95496, 95497])

    def test_typed_uncertain_submit_quarantines_and_continues_without_replay(self):
        from naver_blog_one_shot import NaverPublicationUncertain
        from gh_only.naver_blog_jirum import (
            NaverUncertainPostQuarantined, checkpoint_uncertain_publication,
        )
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        order = []
        def publish(current, *, with_receipt=False):
            row, _ = current.read()
            mid = row["pending"][0]["id"]
            order.append(mid)
            claim_before_publish(current, mid)
            if mid == 95496:
                checkpoint_uncertain_publication(current, mid)
                raise NaverUncertainPostQuarantined(mid)
            url = "https://blog.naver.com/mw5114/224472999999"
            checkpoint_published(current, mid, url)
            return {"source_id": mid, "url": url}
        with patch("gh_only.naver_blog_jirum.publish_one", side_effect=publish), patch(
                "gh_only.naver_blog_jirum.time.sleep"):
            self.assertEqual(publish_batch(store), 0)
        self.assertEqual(order, [95496, 95497])
        self.assertIsNone(store.current["in_flight"])
        self.assertEqual(store.current["pending"], [])
        self.assertIn("95497", store.current["published"])
        self.assertEqual(store.current["skipped"]["95496"]["reason"],
                         "PUBLISH_OUTCOME_UNCONFIRMED_NO_AUTORETRY")
        self.assertEqual(ingest(store.current, [deal(95496)]), (0, 0))

    def test_public_receipt_requires_new_exact_title_and_link(self):
        from naver_blog_one_shot import _recover_public_receipt
        now = datetime.now(timezone.utc)
        from email.utils import format_datetime
        date = format_datetime(now)
        number = "224472999999"
        link = "https://link.coupang.com/a/example"
        cases = [
            ({}, {number: ("title", date)}, f'<a href="{link}">item</a>', number),
            ({number: ("title", date)}, {number: ("title", date)}, f'<a href="{link}">item</a>', None),
            ({}, {number: ("wrong", date)}, f'<a href="{link}">item</a>', None),
            ({}, {number: ("title", date)}, '<a href="https://link.coupang.com/a/wrong">item</a>', None),
            ({}, {number: ("title", date), "224472999998": ("title", date)}, f'<a href="{link}">item</a>', None),
            (None, {number: ("title", date)}, f'<a href="{link}">item</a>', None),
        ]
        for baseline, posts, html, expected in cases:
            with self.subTest(expected=expected, posts=posts), patch(
                    "naver_blog_one_shot._recent_public_posts", return_value=posts), patch(
                    "naver_blog_one_shot._public_receipt_get", return_value=html.encode()):
                self.assertEqual(_recover_public_receipt(baseline, "title", link, now), expected)

    def test_batch_does_not_publish_with_uncertain_claim(self):
        s = state()
        ingest(s, [deal(95496)])
        s["in_flight"] = {"id": 95496, "status": "REVIEW_REQUIRED",
                          "run_id": "previous", "at": datetime.now(timezone.utc).isoformat()}
        store = ConflictStore(initial=s, conflicts=0)
        with patch("gh_only.naver_blog_jirum.publish_one") as publish:
            with self.assertRaisesRegex(RuntimeError, "NEEDS_MANUAL_REVIEW"):
                publish_batch(store)
        publish.assert_not_called()

    def test_checkpoint_visibility_retries_stale_get_without_reposting(self):
        s = state()
        ingest(s, [deal(95496)])
        original = deepcopy(s)
        url = "https://blog.naver.com/mw5114/224472901234"
        done = deepcopy(s)
        done["pending"] = []
        done["published"]["95496"] = {"url": url,
                                         "at": datetime.now(timezone.utc).isoformat()}
        class LaggedStore:
            def __init__(self):
                self.read_count = 0
            def read(self):
                self.read_count += 1
                result = original if self.read_count <= 3 else done
                return deepcopy(result), str(self.read_count)
        slow = LaggedStore()
        with patch("gh_only.naver_blog_jirum.time.sleep") as sleep:
            self.assertTrue(wait_for_batch_checkpoint(slow, 95496, url, max_reads=5))
        self.assertEqual(slow.read_count, 4)
        self.assertEqual(sleep.call_count, 3)

    def test_checkpoint_visibility_timeout_stops_safely_without_retry(self):
        s = state()
        ingest(s, [deal(95496)])
        store = ConflictStore(initial=s, conflicts=0)
        url = "https://blog.naver.com/mw5114/224472901234"
        with patch("gh_only.naver_blog_jirum.time.sleep") as sleep:
            self.assertFalse(wait_for_batch_checkpoint(store, 95496, url, max_reads=3))
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual([x["id"] for x in store.current["pending"]], [95496])
        self.assertIsNone(store.current["in_flight"])

    def test_checkpoint_visibility_rejects_different_published_url(self):
        s = state()
        ingest(s, [deal(95496)])
        s["pending"] = []
        s["published"]["95496"] = {"url": "https://blog.naver.com/mw5114/224472999999",
                                   "at": datetime.now(timezone.utc).isoformat()}
        store = ConflictStore(initial=s, conflicts=0)
        with self.assertRaisesRegex(RuntimeError, "NAVER_BATCH_RECEIPT_CONFLICT_STOP"):
            wait_for_batch_checkpoint(
                store, 95496, "https://blog.naver.com/mw5114/224472901234")

    def test_batch_defers_stale_read_without_second_publish_or_red_failure(self):
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        original = deepcopy(s)
        store = ConflictStore(initial=s, conflicts=0)
        called = []
        def confirmed_publish(current, *, with_receipt=False):
            row, _ = current.read()
            mid = row["pending"][0]["id"]
            url = "https://blog.naver.com/mw5114/224472901234"
            claim_before_publish(current, mid)
            checkpoint_published(current, mid, url)
            called.append(mid)
            return {"source_id": mid, "url": url}
        def never_visible(current, source_id, url):
            self.assertEqual(source_id, 95496)
            self.assertEqual(url, "https://blog.naver.com/mw5114/224472901234")
            return False
        with patch("gh_only.naver_blog_jirum.publish_one",
                   side_effect=confirmed_publish) as post, patch(
                "gh_only.naver_blog_jirum.wait_for_batch_checkpoint",
                side_effect=never_visible):
            self.assertEqual(publish_batch(store), 0)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(called, [95496])
        self.assertIn("95496", store.current["published"])
        self.assertEqual([x["id"] for x in store.current["pending"]], [95497])

    def test_batch_missing_return_receipt_is_fail_closed(self):
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        with patch("gh_only.naver_blog_jirum.publish_one", return_value=None) as post:
            with self.assertRaisesRegex(
                    RuntimeError, "NAVER_BATCH_POST_RETURNED_NO_COMMITTED_RECEIPT"):
                publish_batch(store)
        self.assertEqual(post.call_count, 1)

    def test_batch_limit_is_bounded(self):
        store = ConflictStore(initial=state(), conflicts=0)
        for invalid in (0, 7, -1, True, "4"):
            with self.subTest(value=invalid):
                with self.assertRaisesRegex(ValueError, "NAVER_BATCH_LIMIT_INVALID"):
                    publish_batch(store, max_posts=invalid)

    def test_batch_expiry_handles_confirmed_409(self):
        s = state()
        now = datetime.now(timezone.utc)
        ingest(s, [deal(95496, minutes=65)],
               reference=now - timedelta(minutes=10))
        store = ConflictStore(initial=s, conflicts=1)
        with patch("gh_only.naver_blog_jirum.time.sleep"):
            self.assertEqual(expire_unclaimed_before_next(store), 1)
        self.assertEqual(store.current["pending"], [])
        self.assertEqual(store.current["skipped"]["95496"]["reason"],
                         "STALE_OR_UNKNOWN_TIMESTAMP")
        self.assertIn("95490", store.current["published"])

    def test_known_409_scan_rebases_and_preserves_other_state(self):
        store = ConflictStore()
        with patch("gh_only.naver_blog_jirum.old.collect_since",
                   return_value=[deal(95496)]), patch(
                   "gh_only.naver_blog_jirum.time.sleep"):
            result = scan(store)
        self.assertEqual(result["new"], 1)
        self.assertEqual(store.write_count, 2)
        self.assertEqual(store.current["pending"][0]["id"], 95496)
        self.assertIn("95490", store.current["published"])

    def test_known_409_before_claim_rebases_without_post(self):
        s = state()
        ingest(s, [deal(95496)])
        store = ConflictStore(initial=s, conflicts=1)
        with patch("gh_only.naver_blog_jirum.time.sleep"):
            claim_before_publish(store, 95496)
        self.assertEqual(store.write_count, 2)
        self.assertEqual(store.current["in_flight"]["id"], 95496)
        self.assertIn("95490", store.current["published"])

    def test_known_409_post_receipt_retries_only_state_commit(self):
        s = state()
        ingest(s, [deal(95496)])
        s["in_flight"] = {"id":95496, "status":"REVIEW_REQUIRED",
                          "run_id":"42738963892",
                          "at":datetime.now(timezone.utc).isoformat()}
        store = ConflictStore(initial=s, conflicts=1)
        link = "https://blog.naver.com/mw5114/224471000000"
        with patch("gh_only.naver_blog_jirum.time.sleep"):
            checkpoint_published(store, 95496, link)
        self.assertIsNone(store.current["in_flight"])
        self.assertEqual(store.current["pending"], [])
        self.assertEqual(store.current["published"]["95496"]["url"], link)
        self.assertIn("95490", store.current["published"])
        self.assertEqual(store.write_count, 2)

    def test_409_retry_is_bounded_and_does_not_touch_live_publish(self):
        store = ConflictStore(conflicts=10)
        with patch("gh_only.naver_blog_jirum.old.collect_since",
                   return_value=[deal(95496)]), patch(
                   "gh_only.naver_blog_jirum.time.sleep"):
            with self.assertRaises(NaverStateConflict):
                scan(store)
        self.assertEqual(store.write_count, 5)

    def test_ambiguous_write_error_is_never_retried(self):
        class UncertainStore(ConflictStore):
            def write(self, next_state, sha, message):
                self.write_count += 1
                raise RuntimeError("NAVER_STATE_COMMIT_UNCERTAIN")
        store = UncertainStore()
        with patch("gh_only.naver_blog_jirum.old.collect_since",
                   return_value=[deal(95496)]), patch(
                   "gh_only.naver_blog_jirum.time.sleep"):
            with self.assertRaisesRegex(RuntimeError, "COMMIT_UNCERTAIN"):
                scan(store)
        self.assertEqual(store.write_count, 1)

    def test_long_title_is_safely_shortened_and_keeps_discount(self):
        title = "[쿠팡🔥핫딜] " + ("테팔 인덕션 매직핸즈 스테인리스 프라이팬 22cm + " * 6) + "[30%할인]"
        actual = naver_title(title)
        self.assertLessEqual(len(actual.encode("utf-16-le")) // 2, NAVER_TITLE_MAX_UTF16_UNITS)
        self.assertTrue(actual.startswith("테팔 인덕션"))
        self.assertIn(" 쿠팡 핫딜 [30%할인]", actual)
        self.assertTrue(actual.endswith("[30%할인]"))
        self.assertIn("…", actual)
        self.assertEqual(naver_title("[쿠팡🔥핫딜] 짧은 상품 [25%할인]"),
                         "짧은 상품 쿠팡 핫딜 [25%할인]")
        self.assertEqual(naver_title("[쿠팡🔥핫딜] 짧은 상품"),
                         "짧은 상품 쿠팡 핫딜 특가")
        # Idempotent on an already-SEO title.
        self.assertEqual(naver_title("짧은 상품 쿠팡 핫딜 [25%할인]"),
                         "짧은 상품 쿠팡 핫딜 [25%할인]")

    def test_long_title_with_emoji_stays_within_utf16_limit(self):
        original = "[쿠팡🔥핫딜] " + "📱🥘" * 55 + " [20%할인]"
        actual = naver_title(original)
        self.assertLessEqual(len(actual.encode("utf-16-le")) // 2, NAVER_TITLE_MAX_UTF16_UNITS)
        self.assertTrue(actual.endswith(" [20%할인]"))

    def test_abandoned_claim_quarantine_never_replays(self):
        s = state()
        row = deal(95496, minutes=90)
        ingest(s, [row], reference=datetime.now(timezone.utc) - timedelta(minutes=85))
        s["in_flight"] = {
            "id":95496, "status":"REVIEW_REQUIRED",
            "run_id":"42712155025",
            "at": (datetime.now(timezone.utc) - timedelta(minutes=80)).isoformat()
        }
        validate_state(s)
        self.assertTrue(archive_stale_claim(s))
        self.assertIsNone(s["in_flight"])
        self.assertEqual(s["pending"], [])
        self.assertEqual(s["skipped"]["95496"]["reason"], "PUBLISH_OUTCOME_UNCONFIRMED_NO_AUTORETRY")
        self.assertEqual(s["skipped"]["95496"]["claimed_run_id"], "42712155025")

    def test_recent_claim_remains_locked(self):
        s = state()
        ingest(s, [deal(95496)])
        s["in_flight"] = {
            "id":95496, "status":"REVIEW_REQUIRED",
            "run_id":"999",
            "at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        }
        self.assertFalse(archive_stale_claim(s))
        self.assertEqual(s["pending"][0]["id"], 95496)

    def test_completed_writer_quarantines_recent_claim_without_replay(self):
        from gh_only.naver_blog_jirum import claim_writer_finished
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        s["in_flight"] = {"id": 95496, "status": "REVIEW_REQUIRED",
                          "run_id": "999", "at": datetime.now(timezone.utc).isoformat()}
        store = ConflictStore(initial=s, conflicts=0)
        store.repo = "mw5114-tech/hotdeal-bot"
        with patch.object(store, "api", create=True,
                          return_value={"id": 999, "status": "completed"}), patch(
                "gh_only.naver_blog_jirum.old.collect_since", return_value=[]):
            self.assertTrue(claim_writer_finished(store, s["in_flight"]))
            result = scan(store)
        self.assertTrue(result["ready"])
        self.assertIsNone(store.current["in_flight"])
        self.assertEqual([r["id"] for r in store.current["pending"]], [95497])
        self.assertEqual(store.current["skipped"]["95496"]["reason"],
                         "PUBLISH_OUTCOME_UNCONFIRMED_NO_AUTORETRY")
        self.assertEqual(ingest(store.current, [deal(95496)]), (0, 0))

    def test_active_writer_never_quarantines_even_when_old(self):
        from gh_only.naver_blog_jirum import claim_writer_finished
        s = state()
        ingest(s, [deal(95496)])
        s["in_flight"] = {"id": 95496, "status": "REVIEW_REQUIRED",
                          "run_id": "999", "at": (datetime.now(timezone.utc)
                                                  - timedelta(minutes=40)).isoformat()}
        store = ConflictStore(initial=s, conflicts=0)
        store.repo = "mw5114-tech/hotdeal-bot"
        with patch.object(store, "api", create=True, side_effect=[
                {"id": 999, "status": "in_progress"},
                {"jobs": [{"name": "forward-to-naver-main / naver-blog-fifo",
                           "status": "in_progress"}]}]):
            self.assertFalse(claim_writer_finished(store, s["in_flight"]))
        self.assertFalse(archive_stale_claim(s, writer_finished=False))
        self.assertEqual(s["pending"][0]["id"], 95496)

    def test_finished_naver_job_unlocks_while_parent_timer_active(self):
        from gh_only.naver_blog_jirum import claim_writer_finished
        store = ConflictStore()
        store.repo = "mw5114-tech/hotdeal-bot"
        with patch.object(store, "api", create=True, side_effect=[
                {"id": 999, "status": "in_progress"},
                {"jobs": [{"name": "forward-to-naver-main / naver-blog-fifo",
                           "status": "completed"},
                          {"name": "lowchart-retry-timer", "status": "in_progress"}]}]):
            self.assertTrue(claim_writer_finished(store, {"run_id": "999"}))

    def test_naver_auth_pause_releases_claim_and_resumes_after_secret_change(self):
        from gh_only.naver_blog_jirum import checkpoint_pre_submit_editor_access, naver_auth_blocked
        s = state()
        ingest(s, [deal(95496)])
        store = ConflictStore(initial=s, conflicts=0)
        with patch.dict(os.environ, {"NAVER_BLOG_STORAGE_STATE_JSON": "old-test-session",
                                    "GITHUB_RUN_ID": "auth-test"}):
            claim_before_publish(store, 95496)
            checkpoint_pre_submit_editor_access(store, 95496, 401)
            self.assertTrue(naver_auth_blocked(store.current))
            self.assertIsNone(store.current["in_flight"])
            self.assertTrue(scan(store)["auth"])
            with patch("gh_only.naver_blog_jirum.prepare_next") as prep:
                self.assertEqual(publish_batch(store), 0)
                prep.assert_not_called()
        with patch.dict(os.environ, {"NAVER_BLOG_STORAGE_STATE_JSON": "new-test-session"}):
            self.assertFalse(naver_auth_blocked(store.current))
        self.assertEqual(store.current["pending"][0]["id"], 95496)

    def test_daily_quota_kst_midnight_and_ceiling(self):
        from gh_only.naver_daily_quota import kst_day, allowed, normalized, daily_limit_message
        before = datetime(2026, 12, 7, 14, 59, 59, tzinfo=timezone.utc)
        after = before + timedelta(seconds=1)
        row = {"schema": 1, "day": "2026-12-07", "used": 100, "blocked": False}
        self.assertEqual(kst_day(before), "2026-12-07")
        self.assertFalse(allowed(row, kst_day(before)))
        self.assertEqual(kst_day(after), "2026-12-08")
        self.assertTrue(allowed(row, kst_day(after)))
        self.assertEqual(normalized(row, kst_day(after))["used"], 0)
        row["blocked"] = True
        row["used"] = 3
        self.assertFalse(allowed(row, kst_day(before)))
        self.assertTrue(daily_limit_message("일 발행 가능 개수를 초과하였습니다."))
        self.assertFalse(daily_limit_message("일시적 발행 오류"))

    def test_daily_quota_reserve_100th_then_stop(self):
        from gh_only import naver_daily_quota as q
        row = {"schema": 1, "day": "2026-12-07", "used": 99, "blocked": False}
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), patch.object(
                q, "kst_day", return_value="2026-12-07"), patch.object(
                q, "_read", side_effect=lambda: (dict(row), "sha")), patch.object(
                q, "_write", side_effect=lambda data, sha: row.update(data)) as write:
            q.reserve()
            self.assertEqual(row["used"], 100)
            with self.assertRaises(q.NaverDailyQuotaReached):
                q.reserve()
            self.assertEqual(write.call_count, 1)

    def test_daily_quota_stops_scan_and_batch_before_preparation(self):
        s = state()
        ingest(s, [deal(95496)])
        store = ConflictStore(initial=s, conflicts=0)
        with patch("gh_only.naver_daily_quota.can_publish", return_value=False), patch(
                "gh_only.naver_blog_jirum.old.collect_since") as collect, patch(
                "gh_only.naver_blog_jirum.publish_one") as publish:
            self.assertTrue(scan(store)["quota"])
            with patch("gh_only.naver_blog_jirum.time.sleep") as wait:
                self.assertTrue(scan_with_source_wait(store, 95497)["quota"])
                wait.assert_not_called()
            self.assertEqual(publish_batch(store), 0)
            collect.assert_not_called()
            publish.assert_not_called()
        self.assertEqual(store.current["pending"][0]["id"], 95496)

    def test_daily_quota_releases_only_own_presubmit_claim(self):
        from gh_only.naver_blog_jirum import release_quota_claim
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "quota-run"}):
            claim_before_publish(store, 95496)
            release_quota_claim(store, 95496)
        self.assertIsNone(store.current["in_flight"])
        self.assertEqual([p["id"] for p in store.current["pending"]], [95496, 95497])

    def test_new_fresh_deal_enqueued_once(self):
        s = state()
        n, expired = ingest(s, [deal(95497), deal(95496)])
        self.assertEqual((n, expired), (2, 0))
        self.assertEqual([x["id"] for x in s["pending"]], [95496, 95497])
        self.assertEqual(s["last_scanned_id"], 95497)
        again, _ = ingest(s, [deal(95497)])
        self.assertEqual(again, 0)
        self.assertEqual(len(s["pending"]), 2)

    def test_no_stale_or_unknown_timestamp(self):
        s = state()
        stale = deal(95496, minutes=120)
        missing = deal(95497)
        missing["posted_at_utc"] = None
        n, _ = ingest(s, [stale, missing])
        self.assertEqual(n, 0)
        self.assertEqual(s["pending"], [])
        self.assertEqual(len(s["skipped"]), 2)

    def test_price_missing_and_non_coupang_suppressed(self):
        s = state()
        n, _ = ingest(s, [deal(95496, price=None), deal(95497, kind="other")])
        self.assertEqual(n, 0)
        self.assertFalse(s["pending"])
        self.assertEqual(s["skipped"]["95496"]["reason"], "PRICE_NOT_FOUND")

    def test_prior_watermark_never_backfilled(self):
        s = state()
        n, _ = ingest(s, [deal(95493), deal(95494), deal(95495)])
        self.assertEqual(n, 0)
        self.assertEqual(s["last_scanned_id"], 95495)

    def test_claim_must_reference_pending(self):
        s = state()
        s["in_flight"] = {"id": 95496, "status": "REVIEW_REQUIRED"}
        with self.assertRaisesRegex(ValueError, "NAVER_FIFO_BAD_CLAIM"):
            validate_state(s)

    def test_timestamp_not_inferred(self):
        self.assertFalse(source_fresh({"posted_at_utc": None}))

    def test_naverblog_requires_api_issued_link_with_no_subid_receipt(self):
        good = "https://link.coupang.com/a/AbcDEf1234"
        receipt = {
            "issued_by": "COUPANG_PARTNERS_API", "status": "LINK_READY",
            "partners_link": good, "subid_requested": None,
        }
        self.assertIsNone(validate_naver_link_subid(good, receipt))
        self.assertIsNone(validate_naver_link_subid(
            "https://coupa.ng/AbcDEf1234",
            {**receipt, "partners_link": "https://coupa.ng/AbcDEf1234"}))
        old = ("https://link.coupang.com/re/AFFSDP?"
               "lptag=AF9668915&subid=naverblog&pageKey=123&itemId=456")
        for link, evidence in (
            (old, receipt), (good, None), (good, {**receipt, "subid_requested": "naverblog"}),
            (good, {**receipt, "subid_requested": "cafe"}),
            (good, {k:v for k,v in receipt.items() if k != "subid_requested"}),
            (good, {**receipt, "partners_link": "https://link.coupang.com/a/OtherLink999"}),
            (good, {**receipt, "issued_by": "HAND_COMPOSED"}),
            (good, {**receipt, "status": "NOT_READY"}),
        ):
            with self.subTest(link=link, evidence=evidence):
                with self.assertRaisesRegex(ValueError, "NAVER_BLOG_OFFICIAL_LINK_OR_SUBID_INVALID"):
                    validate_naver_link_subid(link, evidence)

    def test_official_link_replaces_unissued_candidate_exactly_once(self):
        old = ("https://link.coupang.com/re/AFFSDP?"
               "lptag=AF9668915&subid=naverblog&pageKey=12345678&itemId=45678901")
        identity = {"status": "EXACT_ITEM_IDENTIFIED",
                    "product_id": "12345678", "item_id": "45678901",
                    "vendor_item_id": "90123456"}
        draft = {"product_identity": identity, "composed_affiliate_url": old,
                 "caption": {"caption": "🛒 쿠팡에서 상품정보 더보기 : " + old},
                 "affsdp": {"status": "UNISSUED_AFFSDP_CANDIDATE"}}
        issued = "https://link.coupang.com/a/AbcDEf1234"
        with patch("gh_only.coupang_partners_api.create_product_deeplink",
                   return_value={"partners_link": issued, "product_id": "12345678",
                                 "item_id": "45678901", "vendor_item_id": "90123456",
                                 "subid_requested": None}) as called:
            result = apply_official_api_link(draft, 95496)
        called.assert_called_once_with(identity)
        self.assertEqual(result["composed_affiliate_url"], issued)
        self.assertEqual(result["caption"]["caption"].count(issued), 1)
        self.assertNotIn("AFFSDP", result["caption"]["caption"])
        self.assertEqual(result["official_link_receipt"]["telegram_message_id"], 95496)
        self.assertFalse(result["affsdp"]["commission_attribution_verified"])
        self.assertTrue(result["affsdp"]["official_link_issued"])
        self.assertIsNone(validate_naver_link_subid(
            issued, result["official_link_receipt"]))

    def test_official_link_failure_never_uses_unissued_url(self):
        from gh_only.coupang_partners_api import CoupangPartnersError
        old = "https://link.coupang.com/re/AFFSDP?lptag=AF9668915"
        draft = {"product_identity": {
                    "status": "EXACT_ITEM_IDENTIFIED", "product_id": "12345678",
                    "item_id": "45678901", "vendor_item_id": None},
                 "composed_affiliate_url": old,
                 "caption": {"caption": "🛒 쿠팡에서 상품정보 더보기 : " + old}}
        with patch("gh_only.coupang_partners_api.create_product_deeplink",
                   side_effect=CoupangPartnersError("COUPANG_API_HTTP_403")):
            with self.assertRaisesRegex(CoupangPartnersError, "COUPANG_API_HTTP_403"):
                apply_official_api_link(draft, 95496)
        self.assertEqual(draft["composed_affiliate_url"], old)
        self.assertNotIn("official_link_receipt", draft)
        with self.assertRaises(ValueError):
            validate_naver_link_subid(old)

    def test_separate_state_schema(self):
        s = state()
        s["schema"] = "daangn-jirum-manual-fifo-v1"
        with self.assertRaisesRegex(ValueError, "NAVER_FIFO_INVALID_SCHEMA"):
            validate_state(s)



class NewNaverSourceIdentityTests(unittest.TestCase):
    def test_backlog_retries_unresolved_then_publishes_next_in_same_batch(self):
        from gh_only.default_deal_automation import UnresolvedSourceIdentity
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        calls = []
        def publish(current, *, with_receipt=False):
            snapshot, _ = current.read()
            mid = snapshot["pending"][0]["id"]
            calls.append(mid)
            if mid == 95496:
                raise UnresolvedSourceIdentity(mid)
            url = "https://blog.naver.com/mw5114/224472901234"
            claim_before_publish(current, mid)
            checkpoint_published(current, mid, url)
            return {"source_id":mid,"url":url}
        with patch("gh_only.naver_blog_jirum.publish_one",side_effect=publish), patch("gh_only.naver_blog_jirum.time.sleep"):
            self.assertEqual(publish_batch(store),0)
        self.assertEqual(calls,[95496,95496,95497])
        self.assertIn("95496",store.current["skipped"])
        self.assertIn("95497",store.current["published"])
        self.assertEqual(store.current["pending"],[])

    def test_non_coupang_source_skips_first_attempt_and_drains_next(self):
        from gh_only.default_deal_automation import UnresolvedSourceIdentity
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        calls = []
        def publish(current, *, with_receipt=False):
            snapshot, _ = current.read()
            mid = snapshot["pending"][0]["id"]
            calls.append(mid)
            if mid == 95496:
                raise UnresolvedSourceIdentity(mid, {
                    "status": "DEAL1_UNEXPECTED_DESTINATION", "terminal_non_coupang": True})
            url = "https://blog.naver.com/mw5114/224472901234"
            claim_before_publish(current, mid)
            checkpoint_published(current, mid, url)
            return {"source_id": mid, "url": url}
        with patch("gh_only.naver_blog_jirum.publish_one", side_effect=publish), patch(
                "gh_only.naver_blog_jirum.time.sleep") as sleep:
            self.assertEqual(publish_batch(store), 0)
            sleep.assert_not_called()
        self.assertEqual(calls, [95496, 95497])
        self.assertEqual(store.current["skipped"]["95496"]["reason"], "SOURCE_NON_COUPANG_DESTINATION")
        self.assertEqual(store.current["skipped"]["95496"]["attempts"], 1)
        self.assertNotIn("95496", store.current["published"])
        self.assertIn("95497", store.current["published"])
        self.assertEqual(store.current["pending"], [])
        self.assertIsNone(store.current["in_flight"])

    def test_unresolved_source_deferred_then_skipped_without_claim(self):
        from gh_only.default_deal_automation import UnresolvedSourceIdentity
        s = state()
        ingest(s, [deal(95496), deal(95497)])
        store = ConflictStore(initial=s, conflicts=0)
        with patch("gh_only.naver_blog_jirum.publish_one",
                   side_effect=UnresolvedSourceIdentity(95496)), \
             patch("gh_only.naver_blog_jirum.claim_before_publish") as claim:
            self.assertEqual(publish_batch(store, max_posts=1), 0)
            self.assertEqual(store.current["pending"][0]["identity_prepare_failure_count"], 1)
            self.assertEqual(publish_batch(store, max_posts=1), 0)
        claim.assert_not_called()
        self.assertEqual(store.current["skipped"]["95496"]["reason"],
                         "SOURCE_EXACT_ITEM_UNRESOLVED")
        self.assertEqual([x["id"] for x in store.current["pending"]], [95497])
        self.assertIsNone(store.current["in_flight"])



class MuseHandoffTests(unittest.TestCase):
    identity = {"status": "EXACT_ITEM_IDENTIFIED", "url_kind": "coupang_shortlink",
                "product_id": "12345", "item_id": "54321", "vendor_item_id": "123456"}
    link = "https://link.coupang.com/a/owner123"

    def official(self):
        return {**self.identity, "partners_link": self.link, "subid_requested": None}

    def source(self, source_id=95496):
        return {**deal(source_id), "source_text": "[FM코리아/쿠팡] ☆특가 11,900원\n테스트 상품, 200g, 2개\n📦 특가 바로가기\nhttps://link.coupang.com/a/notowner"}

    def test_access_error_never_queries_history_or_photo_again(self):
        from pathlib import Path
        from gh_only.default_deal_automation import enrich_deal
        from gh_only.naver_muse_handoff import LowchartHandoff
        for failure in (
            {"http_status": 403, "status": "LOWCHART_IMAGE_PAGE_REQUEST_ERROR"},
            {"http_status": 429, "status": "LOWCHART_IMAGE_PAGE_REQUEST_ERROR"},
            {"http_status": 404, "status": "LOWCHART_ITEM_PAGE_NOT_FOUND"},
            {"status": "LOWCHART_IMAGE_PAGE_REQUEST_ERROR", "error_type": "TimeoutError"},
            {"http_status": 200, "status": "LOWCHART_PRODUCT_IMAGE_NOT_FOUND"},
        ):
            with self.subTest(failure=failure), \
                 patch.dict(os.environ, {"NAVER_LOWCHART_MUSE_HANDOFF_ENABLED": "true",
                     "JIRUM_LOWCHART_403_RETRY_ENABLED": "false"}), \
                 patch("gh_only.default_deal_automation.lookup_exact_item_photo", return_value=failure) as lookup, \
                 patch("gh_only.default_deal_automation.fetch_one") as history, \
                 patch("gh_only.default_deal_automation.download_exact_photo") as photo:
                with self.assertRaises(LowchartHandoff):
                    enrich_deal(self.source(), Path("."), resolver=lambda _: self.identity,
                                history_fetch=history)
                lookup.assert_called_once()
                history.assert_not_called()
                photo.assert_not_called()

    def test_confirmed_unlisted_200_is_drafted_once_without_submit_or_fallback(self):
        import contextlib, io, json, tempfile
        from pathlib import Path
        from gh_only.naver_muse_handoff import SKIP_REASON
        s = state()
        ingest(s, [self.source()])
        store = ConflictStore(initial=s, conflicts=0)
        unlisted = {"http_status": 200, "status": "LOWCHART_CONFIRMED_UNLISTED_200",
                    "og_image": None, "lowchart_title_verified": False}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"NAVER_LOWCHART_MUSE_HANDOFF_ENABLED": "true",
                         "NAVER_LOWCHART_SKIP_DIRECT_DRAFT_ENABLED": "false",
                         "JIRUM_LOWCHART_403_RETRY_ENABLED": "false",
                         "JIRUM_LOWCHART_DEFERRED_ENABLED": "false",
                         "JIRUM_LOWCHART_BUNDLE_ENABLED": "false",
                         "COUPANG_PARTNER_LPTAG": "test"}), \
             patch("gh_only.naver_blog_jirum.DRAFT_DIR", Path(tmp)), \
             patch("gh_only.default_deal_automation.resolve_source", return_value=self.identity), \
             patch("gh_only.default_deal_automation.lookup_exact_item_photo", return_value=unlisted) as lookup, \
             patch("gh_only.lowchart_price_reference._fetch_one_once") as history, \
             patch("gh_only.default_deal_automation.download_exact_photo") as photo, \
             patch("gh_only.default_deal_automation.lookup_search_product_photo") as fallback, \
             patch("gh_only.coupang_partners_api.create_product_deeplink", return_value=self.official()) as issue, \
             patch("gh_only.naver_blog_deal_publisher.submit_one") as submit, \
             patch("gh_only.lowchart_deferred.park_head") as park, \
             patch("gh_only.naver_daily_quota.can_publish", return_value=True), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(publish_batch(store, max_posts=1), 0)
            lookup.assert_called_once()
            issue.assert_called_once()
            history.assert_not_called()
            photo.assert_not_called()
            fallback.assert_not_called()
            submit.assert_not_called()
            park.assert_not_called()
            audit = store.current["skipped"]["95496"]
            self.assertEqual(audit["reason"], SKIP_REASON)
            receipt = audit["muse_handoff"]
            self.assertEqual(receipt["reason"], "LOWCHART_CONFIRMED_UNLISTED_200")
            self.assertEqual(receipt["status"], "MUSE_DRAFT_READY_NO_POST")
            self.assertFalse(receipt["publish_attempted"])
            self.assertFalse(receipt["automatic_retry"])
            self.assertIn(self.link, receipt["body"])
            self.assertIn("[상품 사진 삽입]", receipt["body"])
            self.assertIn("[가격 그래프 삽입]", receipt["body"])
            self.assertIn("NAVER_MUSE_REASON LOWCHART_CONFIRMED_UNLISTED_200", out.getvalue())
            self.assertEqual(json.loads((Path(tmp) / "95496/muse_handoff.json").read_text()), receipt)
        self.assertEqual(store.current["pending"], [])
        self.assertNotIn("95496", store.current["published"])
        self.assertIsNone(store.current["in_flight"])

    def test_direct_draft_skips_lowchart_entirely(self):
        import contextlib, io, tempfile
        from pathlib import Path
        from gh_only.naver_muse_handoff import SKIP_REASON, direct_draft_enabled
        s = state()
        ingest(s, [self.source()])
        store = ConflictStore(initial=s, conflicts=0)
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"NAVER_LOWCHART_MUSE_HANDOFF_ENABLED": "true",
                         "COUPANG_PARTNER_LPTAG": "test"}), \
             patch("gh_only.naver_blog_jirum.DRAFT_DIR", Path(tmp)), \
             patch("gh_only.naver_blog_jirum.resolve_source", return_value=self.identity) as resolve, \
             patch("gh_only.naver_blog_jirum.enrich_deal") as enrich, \
             patch("gh_only.default_deal_automation.lookup_exact_item_photo") as lookup, \
             patch("gh_only.default_deal_automation.fetch_one") as history, \
             patch("gh_only.coupang_partners_api.create_product_deeplink", return_value=self.official()) as issue, \
             patch("gh_only.naver_blog_deal_publisher.submit_one") as submit, \
             patch("gh_only.naver_daily_quota.can_publish", return_value=True), \
             contextlib.redirect_stdout(io.StringIO()):
            # Flag defaults on in handoff mode; explicit false restores Lowchart.
            self.assertTrue(direct_draft_enabled())
            with patch.dict(os.environ, {"NAVER_LOWCHART_SKIP_DIRECT_DRAFT_ENABLED": "false"}):
                self.assertFalse(direct_draft_enabled())
            self.assertEqual(publish_batch(store, max_posts=1), 0)
            resolve.assert_called_once()
            enrich.assert_not_called()
            lookup.assert_not_called()
            history.assert_not_called()
            issue.assert_called_once()
            submit.assert_not_called()
            audit = store.current["skipped"]["95496"]
            self.assertEqual(audit["reason"], SKIP_REASON)
            receipt = audit["muse_handoff"]
            self.assertEqual(receipt["reason"], "LOWCHART_SKIPPED_DIRECT_DRAFT")
            self.assertEqual(receipt["status"], "MUSE_DRAFT_READY_NO_POST")
            self.assertEqual(receipt["affiliate_link"], self.link)
            self.assertFalse(receipt["publish_attempted"])
        self.assertEqual(store.current["pending"], [])
        self.assertIsNone(store.current["in_flight"])

    def test_history_access_failure_stops_before_any_more_provider_work(self):
        from pathlib import Path
        from gh_only.default_deal_automation import enrich_deal
        from gh_only.naver_muse_handoff import LowchartHandoff
        from gh_only.lowchart_price_reference import build_url
        og = {"http_status": 200, "status": "LOWCHART_EXACT_ITEM_IMAGE",
              "og_title": "테스트 상품, 200g, 2개",
              "og_url": build_url(self.identity["product_id"], self.identity["item_id"]),
              "og_image": "https://thumbnail.coupangcdn.com/test.jpg",
              "lowchart_title_verified": True}
        with patch.dict(os.environ, {"NAVER_LOWCHART_MUSE_HANDOFF_ENABLED": "true",
                                     "JIRUM_LOWCHART_403_RETRY_ENABLED": "false"}), \
             patch("gh_only.default_deal_automation.lookup_exact_item_photo", return_value=og) as lookup, \
             patch("gh_only.default_deal_automation.download_exact_photo") as photo, \
             patch("gh_only.default_deal_automation.fetch_one",
                   return_value={"http_status": 403, "reason": "HTTP_ERROR"}) as history:
            with self.assertRaisesRegex(LowchartHandoff, "LOWCHART_HTTP_403"):
                enrich_deal(self.source(), Path("."), resolver=lambda _: self.identity,
                            history_fetch=history)
            lookup.assert_called_once()
            history.assert_called_once()
            photo.assert_not_called()

    def test_failed_item_logs_real_link_once_and_next_item_publishes(self):
        import contextlib, io, json, tempfile
        from pathlib import Path
        from gh_only.naver_muse_handoff import LowchartHandoff, SKIP_REASON
        s = state()
        ingest(s, [self.source(), self.source(95497)])
        store = ConflictStore(initial=s, conflicts=1)
        def prepare(current):
            row = current.read()[0]["pending"][0]
            if row["id"] == 95496:
                raise LowchartHandoff(row["id"], self.identity, "LOWCHART_HTTP_403")
            return {"source_id": row["id"], "product_id": "12346", "item_id": "54322", "unissued_link": False}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"NAVER_LOWCHART_MUSE_HANDOFF_ENABLED": "true"}), \
             patch("gh_only.naver_blog_jirum.DRAFT_DIR", Path(tmp)), \
             patch("gh_only.naver_blog_jirum.prepare_next", side_effect=prepare) as prep, \
             patch("gh_only.coupang_partners_api.create_product_deeplink", return_value=self.official()) as issue, \
             patch("gh_only.naver_blog_deal_publisher.submit_one", return_value="https://blog.naver.com/mw5114/224472095497") as submit, \
             patch("gh_only.lowchart_deferred.park_head") as park, \
             patch("gh_only.naver_daily_quota.can_publish", return_value=True), \
             patch("gh_only.naver_blog_jirum.time.sleep"), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(publish_batch(store), 0)
            issue.assert_called_once()
            self.assertEqual(prep.call_count, 2)
            submit.assert_called_once()
            self.assertEqual(submit.call_args.args[0]["source_id"], 95497)
            park.assert_not_called()
            audit = store.current["skipped"]["95496"]
            self.assertEqual(audit["reason"], SKIP_REASON)
            receipt = audit["muse_handoff"]
            self.assertEqual(json.loads((Path(tmp) / "95496/muse_handoff.json").read_text()), receipt)
            logs = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines()
                    if line.startswith("NAVER_MUSE_DRAFT ")]
            self.assertEqual(logs, [receipt])
            plain = out.getvalue().split("NAVER_MUSE_TEXT_BEGIN", 1)[1].split("NAVER_MUSE_TEXT_END", 1)[0]
            self.assertIn("NAVER_MUSE_TITLE_PRODUCT 테스트 상품, 200g, 2개", plain)
            self.assertIn("NAVER_MUSE_AFFILIATE_LINK " + self.link, plain)
            self.assertIn("NAVER_MUSE_BODY_BEGIN", plain)
            self.assertIn("(상품 사진 삽입)", plain)
            self.assertIn("(가격 그래프 삽입)", plain)
            self.assertIn("NAVER_MUSE_BODY_END", plain)
            self.assertEqual(receipt["status"], "MUSE_DRAFT_READY_NO_POST")
            self.assertIn(self.link, receipt["body"])
            self.assertIn("테스트 상품, 200g, 2개", receipt["title"])
            self.assertIn("[상품 사진 삽입]", receipt["body"])
            self.assertIn("[가격 그래프 삽입]", receipt["body"])
            self.assertNotIn("notowner", receipt["body"])
            self.assertFalse(receipt["automatic_retry"])
            self.assertFalse(receipt["publish_attempted"])
            self.assertTrue(receipt["manual_completion_required"])
            self.assertEqual(receipt["product_name_source"], "telegram_source_unverified")
            self.assertTrue(receipt["lowchart_item_url"].endswith("12345-54321"))
        self.assertNotIn("95496", store.current["published"])
        self.assertIn("95497", store.current["published"])
        self.assertEqual(store.current["pending"], [])
        self.assertIsNone(store.current["in_flight"])

    def test_old_deferred_marker_never_calls_provider(self):
        from gh_only.naver_blog_jirum import prepare_next, scan
        from gh_only.lowchart_deferred import MARK, KEY
        from gh_only.naver_muse_handoff import LowchartHandoff
        s = state()
        ingest(s, [self.source()])
        row = s["pending"].pop()
        row[MARK] = {"phase": "cache", "not_before": 9999999999,
                     "identity": self.identity, "run_id": "previous"}
        s[KEY] = [row]
        store = ConflictStore(initial=s, conflicts=0)
        with patch.dict(os.environ, {"NAVER_LOWCHART_MUSE_HANDOFF_ENABLED": "true",
                        "JIRUM_LOWCHART_DEFERRED_ENABLED": "false", "COUPANG_PARTNER_LPTAG": "test"}), \
             patch("gh_only.naver_daily_quota.can_publish", return_value=True), \
             patch("gh_only.jirum_manual_queue.collect_since", return_value=[]), \
             patch("gh_only.naver_blog_jirum.make_article") as article, \
             patch("gh_only.lowchart_deferred.reserve_retry") as reserve, \
             patch("gh_only.lowchart_deferred.cache_ready") as cache:
            self.assertTrue(scan(store)["ready"])
            with self.assertRaises(LowchartHandoff):
                prepare_next(store)
            article.assert_not_called()
            reserve.assert_not_called()
            cache.assert_not_called()
            self.assertEqual(store.current[KEY], [])

    def test_api_failure_does_not_use_unissued_or_source_link(self):
        from gh_only.naver_muse_handoff import LowchartHandoff, build_receipt
        s = state()
        ingest(s, [self.source()])
        exc = LowchartHandoff(95496, self.identity, "LOWCHART_HTTP_403")
        with patch("gh_only.coupang_partners_api.create_product_deeplink", side_effect=RuntimeError("private")) as issue:
            receipt = build_receipt(s["pending"][0], exc)
        issue.assert_called_once()
        self.assertEqual(receipt["status"], "MUSE_DRAFT_INCOMPLETE_NO_POST")
        self.assertIsNone(receipt["affiliate_link"])
        self.assertNotIn("notowner", receipt["body"])
        self.assertNotIn("private", str(receipt))

    def test_missing_exact_identity_never_issues_link(self):
        from gh_only.naver_muse_handoff import LowchartHandoff, build_receipt
        s = state()
        ingest(s, [self.source()])
        with patch("gh_only.coupang_partners_api.create_product_deeplink") as issue:
            receipt = build_receipt(s["pending"][0], LowchartHandoff(95496, {}, "EXACT_ITEM_ID_REQUIRED"))
        issue.assert_not_called()
        self.assertEqual(receipt["status"], "MUSE_DRAFT_INCOMPLETE_NO_POST")

    def test_previously_published_same_option_is_not_handed_off(self):
        from gh_only.naver_muse_handoff import LowchartHandoff
        from gh_only.naver_blog_jirum import checkpoint_muse_handoff
        s = state()
        ingest(s, [self.source()])
        s["published"]["95490"] = {**self.identity, "url": "https://blog.naver.com/mw5114/1",
            "at": datetime.now(timezone.utc).isoformat()}
        store = ConflictStore(initial=s, conflicts=0)
        with patch("gh_only.coupang_partners_api.create_product_deeplink") as issue:
            self.assertIsNone(checkpoint_muse_handoff(store, 95496,
                LowchartHandoff(95496, self.identity, "LOWCHART_HTTP_403")))
        issue.assert_not_called()
        self.assertEqual(store.current["skipped"]["95496"]["reason"], "DUPLICATE_PRODUCT_WITHIN_6H")


if __name__ == "__main__":
    unittest.main()
