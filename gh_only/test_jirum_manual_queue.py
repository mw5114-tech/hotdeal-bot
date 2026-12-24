"""Offline FIFO regression tests. Never contact Telegram, GitHub or Daangn."""
import base64
import copy
import io
from urllib import error
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gh_only.jirum_manual_queue import (
    START_AFTER, SCHEMA, check_run_trigger, collect_since, finish, ingest,
    publish_pending, scan, validate_state, kakao_secret_fingerprint,
    freshness_status, expire_pending, scan_with_source_wait,
    archive_abandoned_claim, GithubState, STALE_CLAIM_SECONDS,
    await_published_checkpoint, verify_lowchart_mean_in_article,
    TIMESTAMP_RETRY_GRACE_SECONDS, awaiting_source_timestamp,
    matching_source_timestamp, fetch_exact_source_post,
)


def baseline():
    return {
        "schema": SCHEMA, "last_scanned_id": START_AFTER,
        "pending": [], "in_flight": None,
        "published": {
            "94737": {"status": "ALREADY_PUBLISHED_BEFORE_QUEUE"},
            "94738": {"status": "ALREADY_PUBLISHED_BEFORE_QUEUE"},
            "94743": {"status": "ALREADY_PUBLISHED_BEFORE_QUEUE"},
        },
        "skipped_non_coupang": 0,
    }


def deal(mid, kind="coupang_shortlink", price=12300):
    url = (f"https://link.coupang.com/a/example{mid}"
           if kind == "coupang_shortlink" else "https://example.com/item")
    return {
        "source_message_id": mid,
        "source_post_url": f"https://t.me/jirum/{mid}",
        "original_purchase_url": url,
        "url_kind": kind,
        "source_text": f"상품번호 {mid}\n특가 {price}원",
        "title": f"상품번호 {mid}",
        "sale_price_krw": price,
    }


class FakeStore:
    def __init__(self, value):
        self.value = copy.deepcopy(value)
        self.writes = []

    def read(self):
        return copy.deepcopy(self.value), "sha-test"

    def write(self, state, sha, message):
        if sha != "sha-test":
            raise ValueError("sha mismatch")
        validate_state(state)
        self.value = copy.deepcopy(state)
        self.writes.append(message)


class ManualQueueTests(unittest.TestCase):
    def test_uncertain_submit_records_site_pause_and_does_not_replay_same_option(self):
        from gh_only.jirum_manual_queue import claim, editor_access_block, archive_abandoned_claim
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(initial)
        article = {"product_id": "123", "item_id": "456"}
        claim(store, 94744, "test-submit", article=article)
        finish(store, 94744, "test-submit", {
            "status": "PUBLISH_UNCERTAIN_DO_NOT_RETRY", "submit_attempted": True,
            "submit_observation": {"reason": "DAANGN_SUBMIT_DAILY_LIMIT", "landing": "EDITOR"},
        })
        self.assertEqual(store.value["in_flight"]["status"], "REVIEW_REQUIRED")
        self.assertEqual(editor_access_block(store.value)["reason"], "DAANGN_SUBMIT_DAILY_LIMIT")
        with patch("gh_only.jirum_manual_queue.claim_writer_finished", return_value=True):
            self.assertTrue(archive_abandoned_claim(store))
        self.assertEqual(store.value["skipped_unverifiable"]["94744"]["item_id"], "456")
        # The identical product remains blocked during the rolling six-hour
        # ambiguity window, even if a price changed or the pause has elapsed.
        observed = claim(store, 94745, "test-next", article=article)
        self.assertEqual(observed["skipped_unverifiable"]["94745"]["status"], "DUPLICATE_PRODUCT_WITHIN_6H")
        self.assertIsNone(store.value["in_flight"])

    def test_submit_daily_limit_respects_next_korean_day(self):
        from gh_only.jirum_manual_queue import editor_access_block, publication_pause_seconds
        detected = datetime(2026, 12, 24, 4, 0, tzinfo=timezone.utc)
        block = {"reason": "DAANGN_SUBMIT_DAILY_LIMIT", "detected_at": detected.isoformat(),
                 "source_id": 94744, "http_status": None}
        s = baseline()
        s["editor_access_block"] = block
        self.assertEqual(publication_pause_seconds(block), 11 * 3600 + 1)
        self.assertIsNotNone(editor_access_block(s, reference=detected + timedelta(hours=10)))
        self.assertIsNone(editor_access_block(s, reference=detected + timedelta(hours=11, seconds=1)))
        block["reason"] = "DAANGN_SUBMIT_OUTCOME_UNCERTAIN"
        self.assertIsNotNone(editor_access_block(s, reference=detected + timedelta(minutes=14)))
        self.assertIsNone(editor_access_block(s, reference=detected + timedelta(minutes=15)))


    def test_product_cooldown_uses_publication_time_exact_option_not_price(self):
        from gh_only.jirum_manual_queue import recent_product_publication
        now = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)
        article = {"product_id": "8289313119", "item_id": "3756044249",
                   "vendor_item_id": "999", "sale_price_krw": 10000}
        receipt = {**article, "vendor_item_id": "111", "sale_price_krw": 20000,
                   "at": (now - timedelta(hours=6, seconds=-1)).isoformat()}
        history = {"104391": receipt}
        self.assertEqual(recent_product_publication(history, article, reference=now), "104391")
        self.assertIsNone(recent_product_publication(history, {**article, "item_id": "3756044250"}, reference=now))
        self.assertIsNone(recent_product_publication(history, {**article, "product_id": "8289313120"}, reference=now))
        self.assertIsNone(recent_product_publication(history, article, reference=now + timedelta(seconds=1)))
        self.assertIsNone(recent_product_publication(history, article, reference=now + timedelta(hours=1)))
        self.assertIsNone(recent_product_publication({"legacy": {"at": now.isoformat()}}, article, reference=now))

    def test_daangn_drain_skips_repriced_same_option_and_allows_other_option(self):
        initial, _, _ = ingest(baseline(), [deal(94744, price=20000),
                                             deal(94745, price=10000),
                                             deal(94746, price=9000)])
        store = FakeStore(initial)
        sent = []
        def build(st):
            mid = st["pending"][0]["id"]
            return {"source_id": mid, "product_id": "100", "item_id": "201" if mid == 94746 else "200",
                    "vendor_item_id": str(mid), "sale_price_krw": st["pending"][0]["sale_price_krw"]}
        def post(article):
            sent.append(article["source_id"])
            return {"status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                    "post_url": "https://cafe.daangn.com/posts/" + str(article["source_id"]),
                    "submit_attempted": True}
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "dedup-test", "DAANGN_BUSAN_CAFE_MODE": "false",
                                     "JIRUM_REQUIRE_FRESH_POST": "false"}), \
             patch("gh_only.jirum_manual_queue.build_next", side_effect=build), \
             patch("gh_only.jirum_manual_publisher.publish_one", side_effect=post):
            self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
        self.assertEqual(sent, [94744, 94746])
        self.assertEqual(store.value["skipped_unverifiable"]["94745"]["status"], "DUPLICATE_PRODUCT_WITHIN_6H")
        self.assertEqual(store.value["skipped_unverifiable"]["94745"]["previous_source_id"], "94744")
        self.assertEqual(store.value["published"]["94744"]["item_id"], "200")
        self.assertEqual(store.value["pending"], [])
        self.assertIsNone(store.value["in_flight"])

    def test_missing_price_scan_excludes_only_invalid_deals_for_both_cafes(self):
        for busan in ("false", "true"):
            with self.subTest(busan=busan), patch.dict(os.environ, {"DAANGN_BUSAN_CAFE_MODE": busan}):
                initial = baseline()
                rows = [deal(94744, price=None), deal(94745, price=12300),
                        deal(94746, price=0), deal(94747, price="33000"),
                        deal(94748, price=True), deal(94749, price=-1)]
                rows[0]["source_text"] = "어미새 기타 약 3.3만원\n알로 손난로 보조배터리 3.3/산리오 손난로2.3"
                out, added, ignored = ingest(initial, rows)
                self.assertEqual((added, ignored), (1, 0))
                self.assertEqual(out["last_scanned_id"], 94749)
                self.assertEqual([r["id"] for r in out["pending"]], [94745])
                self.assertEqual(set(out["skipped_unverifiable"]), {"94744", "94746", "94747", "94748", "94749"})
                self.assertTrue(all(r["status"] == "PRICE_NOT_FOUND" for r in out["skipped_unverifiable"].values()))
                self.assertEqual(ingest(out, rows)[0], out)
                self.assertEqual(initial["pending"], [])

    def test_legacy_missing_price_head_archived_then_next_deal_publishes(self):
        for busan in ("false", "true"):
            with self.subTest(busan=busan):
                initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
                initial["pending"][0]["sale_price_krw"] = None
                store = FakeStore(initial)
                article = {"source_id": 94745, "title": "상품 [50%할인]",
                           "busan_price_evidence": {"display_pct": 50, "sale": 5000,
                                "reference": 10000, "reference_source": "lowchart_public_history"}}
                with patch.dict(os.environ, {"GITHUB_RUN_ID": "missing-price",
                                             "DAANGN_BUSAN_CAFE_MODE": busan,
                                             "JIRUM_REQUIRE_FRESH_POST": "false"}), \
                     patch("gh_only.jirum_manual_queue.build_next", return_value=article) as build, \
                     patch("gh_only.jirum_manual_publisher.publish_one", return_value={
                         "status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                         "post_url": "https://cafe.daangn.com/posts/verified",
                         "submit_attempted": True}) as publish:
                    self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
                build.assert_called_once()
                self.assertEqual(build.call_args.args[0]["pending"][0]["id"], 94745)
                publish.assert_called_once_with(article)
                self.assertEqual(store.value["skipped_unverifiable"]["94744"]["status"], "PRICE_NOT_FOUND")
                self.assertEqual(store.value["published"]["94745"]["status"], "PUBLISHED_VERIFIED")
                self.assertEqual(store.value["pending"], [])
                self.assertIsNone(store.value["in_flight"])

    def test_missing_price_checkpoint_waits_for_stale_reads(self):
        from gh_only.jirum_manual_queue import archive_unverifiable
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        initial["pending"][0]["sale_price_krw"] = None
        class LaggingPriceStore(FakeStore):
            remaining = 0
            def write(self, state, sha, message):
                self.old = copy.deepcopy(self.value)
                super().write(state, sha, message)
                self.remaining = 2
            def read(self):
                if self.remaining:
                    self.remaining -= 1
                    return copy.deepcopy(self.old), "sha-test"
                return super().read()
        store = LaggingPriceStore(initial)
        waits = []
        observed = archive_unverifiable(store, 94744, "PRICE_NOT_FOUND", sleeper=waits.append)
        self.assertEqual(waits, [1, 1])
        self.assertEqual(len(store.writes), 1)
        self.assertEqual(observed["skipped_unverifiable"]["94744"]["status"], "PRICE_NOT_FOUND")
        self.assertEqual([r["id"] for r in observed["pending"]], [94745])

    def test_price_skip_never_removes_valid_price_or_claim(self):
        from gh_only.jirum_manual_queue import archive_unverifiable
        initial, _, _ = ingest(baseline(), [deal(94744)])
        store = FakeStore(initial)
        with self.assertRaisesRegex(RuntimeError, "SOURCE_PRICE_CHANGED_BEFORE_SKIP"):
            archive_unverifiable(store, 94744, "PRICE_NOT_FOUND")
        self.assertEqual(store.writes, [])
        store.value["pending"][0]["sale_price_krw"] = None
        store.value["in_flight"] = {"id": 94744, "status": "CLAIMED", "run_id": "other"}
        with self.assertRaisesRegex(RuntimeError, "QUEUE_CHANGED_BEFORE_IMAGE_SKIP"):
            archive_unverifiable(store, 94744, "PRICE_NOT_FOUND")
        self.assertEqual(store.writes, [])


    def test_history_archive_preserves_guards_recent_pending_and_uncertain(self):
        from gh_only.jirum_manual_queue import plan_fifo_archive
        s = baseline()
        s["last_scanned_id"] = 97000
        old = "2026-01-01T00:00:00+00:00"
        now = datetime(2026, 2, 1, tzinfo=timezone.utc)
        s["published"].update({
            "95000": {"status": "PUBLISHED_VERIFIED", "at": old, "post_url": "https://cafe.daangn.com/old"},
            "95001": {"status": "PUBLISHED_AWAITING_MUSE", "at": old},
            "95002": {"status": "PUBLISHED_VERIFIED", "at": now.isoformat()},
            "96999": {"status": "PUBLISHED_VERIFIED", "at": old},
        })
        s["skipped_unverifiable"] = {
            "95003": {"status": "PUBLISH_OUTCOME_UNKNOWN_NO_RETRY", "at": old},
            "95004": {"status": "PHOTO_EVIDENCE_UNAVAILABLE", "at": old},
        }
        s["pending"] = [{"id": 96000}]
        compact, archive = plan_fifo_archive(s, reference=now, trigger_bytes=0)
        validate_state(compact)
        self.assertEqual(archive["records"]["published"], {"95000": s["published"]["95000"]})
        self.assertEqual(archive["records"]["skipped_unverifiable"], {"95004": s["skipped_unverifiable"]["95004"]})
        self.assertEqual(compact["pending"], s["pending"])
        self.assertEqual(compact["last_scanned_id"], 97000)
        self.assertEqual(compact["archived_through_id"], 95004)
        self.assertIn("95001", compact["published"])
        self.assertIn("95002", compact["published"])
        self.assertIn("96999", compact["published"])
        self.assertIn("95003", compact["skipped_unverifiable"])
        self.assertIn("95000", s["published"])
        replay = copy.deepcopy(compact)
        replay["pending"] = [{"id": 95000}]
        with self.assertRaisesRegex(ValueError, "ARCHIVED_WATERMARK"):
            validate_state(replay)
        s["in_flight"] = {"id": 96000, "status": "CLAIMED"}
        self.assertIsNone(plan_fifo_archive(s, reference=now, trigger_bytes=0)[1])

    def test_history_archive_write_before_compaction_and_no_delete_on_failure(self):
        from gh_only.jirum_manual_queue import compact_fifo_history, plan_fifo_archive
        from unittest.mock import Mock
        s = baseline()
        s["last_scanned_id"] = 97000
        s["published"]["95000"] = {"status": "PUBLISHED_VERIFIED", "at": "2020-01-01T00:00:00+00:00"}
        compact, archive = plan_fifo_archive(s, trigger_bytes=0)
        store = FakeStore(s)
        store.persist_history_archive = Mock(side_effect=RuntimeError("archive failed"))
        with patch("gh_only.jirum_manual_queue.plan_fifo_archive", return_value=(compact, archive)):
            with self.assertRaisesRegex(RuntimeError, "archive failed"):
                compact_fifo_history(store, s, "sha-test", validator=validate_state)
            self.assertEqual(store.writes, [])
            self.assertEqual(store.value, s)
            store.persist_history_archive = Mock()
            result, _ = compact_fifo_history(store, s, "sha-test", validator=validate_state)
        self.assertEqual(result, compact)
        self.assertEqual(len(store.writes), 1)
        store.persist_history_archive.assert_called_once_with(archive)

    def test_history_archive_api_immutable_confirmed_before_removal(self):
        from unittest.mock import Mock
        archive = {"schema": "fifo-history-archive-v1", "records": {"published": {"95000": {"status": "PUBLISHED_VERIFIED"}}}}
        raw = (json.dumps(archive, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
        missing = error.HTTPError("https://api.github.com/", 404, "missing", {}, None)
        verified = {"type": "file", "content": base64.b64encode(raw).decode()}
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "mw5114-tech/hotdeal-bot", "GH_STATE_TOKEN": "offline"}):
            store = GithubState()
        store.api = Mock(side_effect=[missing, {"commit": {"sha": "ok"}}, verified])
        store.persist_history_archive(archive)
        self.assertEqual([c.args[0] for c in store.api.call_args_list], ["GET", "PUT", "GET"])
        self.assertIn("/state/fifo_archive/", store.api.call_args.kwargs["url"])
        store.api = Mock(return_value=verified)
        store.persist_history_archive(archive)
        store.api.assert_called_once()
        store.api = Mock(return_value={"type": "file", "content": base64.b64encode(b"wrong").decode()})
        with self.assertRaisesRegex(RuntimeError, "IMMUTABLE_CONFLICT"):
            store.persist_history_archive(archive)
        store.api.assert_called_once()

    def test_lowchart_mean_must_survive_final_daangn_draft(self):
        caption = {
            "comparison_reference_source": "lowchart_public_history",
            "comparison_reference_price_krw": 8857,
        }
        verify_lowchart_mean_in_article(
            caption, "짜왕 8개\n💸 쿠팡 평소 판매가 : 약 8,857원\n"
        )
        with self.assertRaisesRegex(
            RuntimeError, "LOWCHART_AVERAGE_DROPPED_FROM_POST_NO_SUBMIT"
        ):
            verify_lowchart_mean_in_article(
                caption, "짜왕 8개\n💸 쿠팡 평소 판매가 : 확인 중\n"
            )
        with self.assertRaisesRegex(
            RuntimeError, "LOWCHART_AVERAGE_DROPPED_FROM_POST_NO_SUBMIT"
        ):
            verify_lowchart_mean_in_article(
                {**caption, "comparison_reference_price_krw": None},
                "짜왕 8개"
            )


    def test_github_409_from_other_file_retries_only_same_blob_sha(self):
        """Naver moving main must not permanently fail Daangn's FIFO PUT."""
        st = baseline()
        original = copy.deepcopy(st)
        # The desired state MUST differ from the on-disk snapshot.
        # Otherwise the write correctly concludes it was already committed.
        st["last_scanned_id"] += 1
        gh = object.__new__(GithubState)
        put_conflict = error.HTTPError("https://api.github.com/test", 409,
                                       "Conflict", None, None)
        with patch.object(gh, "api", side_effect=[
            put_conflict, {"commit": {"sha": "safe-new-commit"}}
        ]) as api, patch.object(gh, "read", return_value=(original, "old-sha")) as read, \
                patch("gh_only.jirum_manual_queue.time.sleep") as sleep:
            gh.write(st, "old-sha", "state: test safe 409")
        self.assertEqual(api.call_count, 2)
        self.assertEqual(read.call_count, 1)
        sleep.assert_called_once()

    def test_github_409_never_overwrites_changed_daangn_fifo(self):
        st = baseline()
        other = copy.deepcopy(st)
        other["last_scanned_id"] += 1
        gh = object.__new__(GithubState)
        conflict = error.HTTPError("https://api.github.com/test", 409,
                                   "Conflict", None, None)
        with patch.object(gh, "api", side_effect=conflict) as api, \
             patch.object(gh, "read", return_value=(other, "new-sha")):
            with self.assertRaisesRegex(RuntimeError,
                                       "DAANGN_STATE_FILE_CHANGED_NO_BLIND_REBASE"):
                gh.write(st, "old-sha", "state: test changed file")
        api.assert_called_once()

    def test_github_409_confirmed_existing_commit_never_retries_put(self):
        st = baseline()
        gh = object.__new__(GithubState)
        conflict = error.HTTPError("https://api.github.com/test", 409,
                                   "Conflict", None, None)
        with patch.object(gh, "api", side_effect=conflict) as api, \
             patch.object(gh, "read", return_value=(copy.deepcopy(st), "another-sha")):
            gh.write(st, "old-sha", "state: test already committed")
        api.assert_called_once()

    def test_unknown_5xx_commit_never_blindly_retries(self):
        st = baseline()
        different = copy.deepcopy(st)
        different["last_scanned_id"] += 1
        gh = object.__new__(GithubState)
        exc = error.HTTPError("https://api.github.com/test", 502,
                              "Bad Gateway", None, None)
        with patch.object(gh, "api", side_effect=exc) as api, \
             patch.object(gh, "read", return_value=(different, "other-sha")):
            with self.assertRaisesRegex(RuntimeError,
                                       "STATE_COMMIT_UNCERTAIN_NO_BLIND_RETRY"):
                gh.write(st, "old-sha", "state: uncertain")
        api.assert_called_once()

    def test_published_checkpoint_waits_for_visible_receipt_no_repost(self):
        before, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        before["in_flight"] = {
            "id": 94744, "status": "CLAIMED",
            "run_id": "real-run", "at": datetime.now(timezone.utc).isoformat()
        }
        after = copy.deepcopy(before)
        after["pending"].pop(0)
        after["in_flight"] = None
        url = "https://cafe.daangn.com/kupang-teuggaye/posts/one"
        after["published"]["94744"] = {
            "status": "PUBLISHED_VERIFIED", "post_url": url,
            "run_id": "real-run"
        }
        class DelayedStore:
            def __init__(self): self.n = 0
            def read(self):
                self.n += 1
                return copy.deepcopy(before if self.n <= 2 else after), "sha"
        store = DelayedStore()
        sleeps = []
        await_published_checkpoint(store, 94744, "real-run", url,
                                   sleeper=lambda n: sleeps.append(n))
        self.assertEqual(store.n, 3)
        self.assertEqual(sleeps, [1, 1])

    def test_drain_does_not_read_old_claim_again_after_confirmed_last_post(self):
        state, _, _ = ingest(baseline(), [deal(94744)])
        class RegressingStore(FakeStore):
            def __init__(self, value):
                super().__init__(value)
                self.old_claim = None
                self.after_finish = 0
            def write(self, state, sha, message):
                before = copy.deepcopy(self.value)
                super().write(state, sha, message)
                if "finalize Jirum" in message:
                    self.old_claim = before
            def read(self):
                if self.old_claim is not None:
                    self.after_finish += 1
                    if self.after_finish == 2:
                        return copy.deepcopy(self.old_claim), "sha-test"
                return super().read()
        store = RegressingStore(state)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-regression",
                                     "DAANGN_BUSAN_CAFE_MODE": "false",
                                     "JIRUM_REQUIRE_FRESH_POST": "false"}), \
             patch("gh_only.jirum_manual_queue.build_next",
                   return_value={"source_id": 94744}) as build, \
             patch("gh_only.jirum_manual_publisher.publish_one",
                   return_value={"status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                                 "post_url": "https://cafe.daangn.com/posts/94744",
                                 "submit_attempted": True}) as publish:
            self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
        self.assertEqual(store.after_finish, 1)
        self.assertEqual(store.value["pending"], [])
        self.assertIsNone(store.value["in_flight"])
        self.assertEqual(len(store.writes), 2)
        publish.assert_called_once()
        build.assert_called_once()

    def test_checkpoint_receipt_mismatch_stops_without_reposting(self):
        st, _, _ = ingest(baseline(), [deal(94744)])
        st["in_flight"] = None
        st["pending"] = []
        st["published"]["94744"] = {
            "status": "PUBLISHED_VERIFIED",
            "post_url": "https://cafe.daangn.com/kupang-teuggaye/posts/different",
            "run_id": "other-run"
        }
        store = FakeStore(st)
        with self.assertRaisesRegex(RuntimeError,
                                   "DAANGN_PUBLISHED_RECEIPT_CONFLICT_NO_REPOST"):
            await_published_checkpoint(
                store, 94744, "this-run",
                "https://cafe.daangn.com/kupang-teuggaye/posts/expected",
                sleeper=lambda _: None
            )

    def test_busan_skip_waits_for_visibility_and_drains_next_without_rebuilding(self):
        from gh_only.jirum_manual_queue import skip_busan_discount
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        class LaggingStore(FakeStore):
            def __init__(self, value):
                super().__init__(value)
                self.old = None
                self.remaining = 0
            def write(self, state, sha, message):
                before = copy.deepcopy(self.value)
                super().write(state, sha, message)
                if "Busan cafe skip" in message:
                    self.old = before
                    self.remaining = 2
            def read(self):
                if self.remaining:
                    self.remaining -= 1
                    return copy.deepcopy(self.old), "sha-test"
                return super().read()
        store = LaggingStore(initial)
        built = []
        def build(st):
            sid = st["pending"][0]["id"]
            built.append(sid)
            return {"source_id": sid, "title": "상품 [5%할인]",
                    "busan_price_evidence": {"display_pct": 5, "sale": 9500,
                        "reference": 10000, "reference_source": "lowchart_public_history"}}
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "busan-lag",
                                     "DAANGN_BUSAN_CAFE_MODE": "true",
                                     "JIRUM_REQUIRE_FRESH_POST": "false"}), \
             patch("gh_only.jirum_manual_queue.build_next", side_effect=build), \
             patch("gh_only.jirum_manual_queue.time.sleep") as sleep, \
             patch("gh_only.jirum_manual_publisher.publish_one") as publish:
            self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
        self.assertEqual(built, [94744, 94745])
        self.assertEqual(len(store.writes), 2)
        self.assertEqual(sleep.call_count, 4)
        self.assertEqual(store.value["pending"], [])
        self.assertEqual(set(store.value["skipped_busan_discount"]), {"94744", "94745"})
        self.assertIsNone(store.value["in_flight"])
        publish.assert_not_called()

    def test_busan_skip_is_idempotent_but_does_not_remove_next_or_conflicting_row(self):
        from gh_only.jirum_manual_queue import skip_busan_discount
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(initial)
        article = {"source_id": 94744, "title": "상품 [5%할인]",
                   "busan_price_evidence": {"display_pct": 5, "sale": 9500,
                       "reference": 10000, "reference_source": "lowchart_public_history"}}
        with patch.dict(os.environ, {"DAANGN_BUSAN_CAFE_MODE": "true"}):
            first = skip_busan_discount(store, 94744, article)
            second = skip_busan_discount(store, 94744, article)
            self.assertEqual(first, second)
            with self.assertRaisesRegex(RuntimeError, "BUSAN_SKIP_CHECKPOINT_CONFLICT"):
                skip_busan_discount(store, 94744, {**article,
                    "busan_price_evidence": {**article["busan_price_evidence"], "display_pct": 10}})
        self.assertEqual(len(store.writes), 1)
        self.assertEqual([r["id"] for r in store.value["pending"]], [94745])

    def test_busan_unconfirmed_skip_stops_without_another_write_or_publish(self):
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        class NeverVisible(FakeStore):
            def read(self):
                return copy.deepcopy(initial), "sha-test"
        store = NeverVisible(initial)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "busan-timeout",
                                     "DAANGN_BUSAN_CAFE_MODE": "true",
                                     "JIRUM_REQUIRE_FRESH_POST": "false"}), \
             patch("gh_only.jirum_manual_queue.build_next",
                   return_value={"source_id": 94744}) as build, \
             patch("gh_only.jirum_manual_queue.time.sleep"), \
             patch("gh_only.jirum_manual_publisher.publish_one") as publish:
            with self.assertRaisesRegex(RuntimeError, "BUSAN_SKIP_CHECKPOINT_NOT_YET_VISIBLE"):
                publish_pending(store, drain=True, clock=lambda: 0)
        self.assertEqual(len(store.writes), 1)
        build.assert_called_once()
        publish.assert_not_called()

    def test_busan_skip_refuses_conflicting_claim_or_published_receipt(self):
        from gh_only.jirum_manual_queue import await_busan_skip_checkpoint
        before, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        receipt = {"status": "NOT_VERIFIED_OVER_30", "display_pct": 5,
                   "reference_source": "lowchart_public_history", "at": "time"}
        claimed = copy.deepcopy(before)
        claimed["in_flight"] = {"id": 94744, "status": "CLAIMED"}
        published = copy.deepcopy(before)
        published["pending"].pop(0)
        published["published"]["94744"] = {"status": "PUBLISHED_VERIFIED"}
        conflicting = copy.deepcopy(before)
        conflicting["pending"].pop(0)
        conflicting["skipped_busan_discount"] = {"94744": {**receipt, "display_pct": 10}}
        for value in (claimed, published, conflicting):
            store = FakeStore(value)
            with self.assertRaisesRegex(RuntimeError, "BUSAN_SKIP_CHECKPOINT_CONFLICT"):
                await_busan_skip_checkpoint(store, 94744, receipt, sleeper=lambda _: None)
            self.assertEqual(store.writes, [])

    def test_busan_rounded_45_percent_requires_matching_verified_prices(self):
        from gh_only.jirum_manual_queue import busan_discount_eligible
        for pct, sale, expected in ((25, 7251, False), (30, 7251, False),
                                    (30, 7250, False), (30, 7000, False),
                                    (30, 6751, False), (30, 6750, False),
                                    (35, 6750, False), (35, 6500, False),
                                    (40, 6000, False), (40, 5751, False), (45, 5751, False),
                                    (45, 5750, True), (45, 5600, True),
                                    (45, 5501, True), (45, 5500, True),
                                    (45, 5251, True), (45, 5250, False),
                                    (50, 5250, True), (50, 5600, False),
                                    (46, 5400, False), (95, 500, True),
                                    (95, 100, True), (96, 400, False)):
            with self.subTest(pct=pct, sale=sale):
                article = {"title": f"상품 [{pct}%할인]", "busan_price_evidence": {
                    "display_pct": pct, "sale": sale, "reference": 10000,
                    "reference_source": "lowchart_public_history"}}
                self.assertEqual(busan_discount_eligible(article), expected)
        article = {"title": "상품 [45%할인]", "busan_price_evidence": {
            "display_pct": 45, "sale": 5500, "reference": 10000,
            "reference_source": "fallcent_observed_average", "similar_only": True}}
        self.assertFalse(busan_discount_eligible(article))
        paper = {"title": "크린랩 크린 종이호일 [45%할인]", "busan_price_evidence": {
            "display_pct": 45, "sale": 4130, "reference": 7447,
            "reference_source": "lowchart_public_history"}}
        self.assertTrue(busan_discount_eligible(paper))
        self.assertFalse(busan_discount_eligible({**paper, "title": "상품 [50%할인]"}))

    def test_busan_rounded_45_percent_drains_and_checkpoints_verified_post(self):
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(initial)
        def build(st):
            sid = st["pending"][0]["id"]
            pct, sale = (40, 5751) if sid == 94744 else (45, 5750)
            return {"source_id": sid, "title": f"상품 [{pct}%할인]",
                    "busan_price_evidence": {"display_pct": pct, "sale": sale,
                        "reference": 10000, "reference_source": "lowchart_public_history"}}
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "busan-inclusive-45",
                                     "DAANGN_BUSAN_CAFE_MODE": "true",
                                     "JIRUM_REQUIRE_FRESH_POST": "false"}), \
             patch("gh_only.jirum_manual_queue.build_next", side_effect=build), \
             patch("gh_only.jirum_manual_publisher.publish_one", return_value={
                 "status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                 "post_url": "https://cafe.daangn.com/f97o44/posts/verified45",
                 "submit_attempted": True}) as publish:
            self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
        self.assertEqual(publish.call_count, 1)
        self.assertEqual(publish.call_args.args[0]["source_id"], 94745)
        self.assertEqual(store.value["skipped_busan_discount"]["94744"]["status"],
                         "NOT_VERIFIED_AT_LEAST_45")
        self.assertEqual(store.value["published"]["94745"]["status"], "PUBLISHED_VERIFIED")
        self.assertEqual(store.value["pending"], [])
        self.assertIsNone(store.value["in_flight"])

    def test_busan_historical_45_skip_receipts_still_validate(self):
        from gh_only.jirum_manual_queue import validate_state
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        state["pending"] = []
        state["skipped_busan_discount"] = {
            "94744": {"status": "NOT_VERIFIED_AT_LEAST_45", "display_pct": 35,
                      "reference_source": "lowchart_public_history", "at": "time"},
            "94745": {"status": "NOT_VERIFIED_AT_LEAST_30", "display_pct": 25,
                      "reference_source": "lowchart_public_history", "at": "time"},
        }
        validate_state(state)

    def test_busan_malformed_discount_basis_fails_closed(self):
        from gh_only.jirum_manual_queue import busan_discount_eligible
        self.assertFalse(busan_discount_eligible({
            "title": "상품 [45%할인]", "busan_price_evidence": {
                "display_pct": 45, "sale": 5500, "reference": 10000,
                "reference_source": ["lowchart_public_history"]}}))

    def test_exact_source_timestamp_recovers_new_untimed_coupang_deal(self):
        now = datetime.now(timezone.utc)
        source = deal(94744)
        source["posted_at_utc"] = None
        store = FakeStore(baseline())
        exact = {**source, "posted_at_utc": now.isoformat()}
        with patch.dict(os.environ, {"JIRUM_REQUIRE_FRESH_POST": "true"}):
            with patch("gh_only.jirum_manual_queue.collect_since",
                       return_value=[source]):
                with patch("gh_only.jirum_manual_queue.enrich_posts", return_value=[]):
                    result = scan(
                        store, latest_fetch=lambda: "<div>test</div>",
                        timestamp_fetcher=lambda source_id: exact,
                    )
        self.assertEqual(result["status"], "READY_ONE")
        self.assertTrue(result["has_deal"])
        self.assertEqual(result["source_id"], 94744)
        self.assertEqual(store.value["pending"][0]["posted_at_utc"], now.isoformat())
        self.assertIsNone(store.value["in_flight"])
        self.assertEqual(len(store.writes), 1)

    def test_missing_source_timestamp_waits_without_browser_or_click(self):
        source = deal(94744)
        source["posted_at_utc"] = None
        store = FakeStore(baseline())
        with patch.dict(os.environ, {"JIRUM_REQUIRE_FRESH_POST": "true"}):
            with patch("gh_only.jirum_manual_queue.collect_since",
                       return_value=[source]):
                with patch("gh_only.jirum_manual_queue.enrich_posts", return_value=[]):
                    result = scan(
                        store, latest_fetch=lambda: "<div>test</div>",
                        timestamp_fetcher=lambda source_id: None,
                    )
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "test-run"}):
                with patch("gh_only.jirum_manual_queue.build_next") as build:
                    self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
                    build.assert_not_called()
        self.assertEqual(result["status"], "WAIT_SOURCE_TIMESTAMP")
        self.assertFalse(result["has_deal"])
        self.assertEqual([x["id"] for x in store.value["pending"]], [94744])
        self.assertIsNotNone(store.value["pending"][0]["first_seen_at_utc"])
        self.assertIsNone(store.value["in_flight"])

    def test_unverified_timestamp_expires_after_short_grace_not_falsely_fresh(self):
        now = datetime(2026, 11, 4, 0, 0, tzinfo=timezone.utc)
        s, _, _ = ingest(baseline(), [deal(94744)], first_seen_at_utc=now.isoformat())
        self.assertTrue(awaiting_source_timestamp(s["pending"][0], reference=now))
        still, n = expire_pending(
            s, reference=now + timedelta(seconds=TIMESTAMP_RETRY_GRACE_SECONDS - 1)
        )
        self.assertEqual(n, 0)
        self.assertEqual(len(still["pending"]), 1)
        expired, n = expire_pending(
            still, reference=now + timedelta(seconds=TIMESTAMP_RETRY_GRACE_SECONDS)
        )
        self.assertEqual(n, 1)
        self.assertEqual(expired["skipped_expired"]["94744"]["status"], "POSTED_AT_UNKNOWN")
        self.assertEqual(expired["pending"], [])
        self.assertNotIn("94744", expired["published"])

    def test_existing_untimed_legacy_still_fails_closed_without_fake_time(self):
        s, _, _ = ingest(baseline(), [deal(94744)])
        self.assertNotIn("first_seen_at_utc", s["pending"][0])
        self.assertFalse(awaiting_source_timestamp(s["pending"][0]))
        expired, count = expire_pending(s)
        self.assertEqual(count, 1)
        self.assertEqual(expired["skipped_expired"]["94744"]["status"], "POSTED_AT_UNKNOWN")

    def test_different_message_or_link_cannot_supply_timestamp(self):
        source = deal(94744)
        moment = datetime.now(timezone.utc).isoformat()
        good = {**source, "posted_at_utc": moment}
        self.assertEqual(matching_source_timestamp({
            "id": 94744, "original_purchase_url": source["original_purchase_url"],
        }, good), moment)
        self.assertIsNone(matching_source_timestamp({
            "id": 94744, "original_purchase_url": source["original_purchase_url"],
        }, {**good, "source_message_id": 94745}))
        self.assertIsNone(matching_source_timestamp({
            "id": 94744, "original_purchase_url": source["original_purchase_url"],
        }, {**good, "original_purchase_url": "https://link.coupang.com/a/wrong"}))
        self.assertIsNone(matching_source_timestamp({
            "id": 94744, "original_purchase_url": source["original_purchase_url"],
        }, {**good, "posted_at_utc": "2026-11-04T00:00:00"}))

    def test_exact_history_lookup_uses_bounded_id_and_no_guess(self):
        d = deal(94744)
        with patch("gh_only.jirum_manual_queue.older_html",
                   return_value="mock history") as older:
            with patch("gh_only.jirum_manual_queue.enrich_posts",
                       return_value=[deal(94743), d]) as enrich:
                item = fetch_exact_source_post(94744)
        self.assertEqual(item["source_message_id"], 94744)
        older.assert_called_once_with(94745)
        enrich.assert_called_once_with("mock history", max_posts=200)
        with self.assertRaisesRegex(ValueError, "INVALID_TELEGRAM_SOURCE_ID"):
            fetch_exact_source_post(-1)

    def test_event_rechecks_when_id_visible_but_timestamp_not_yet_available(self):
        store = FakeStore(baseline())
        delayed = {"status": "WAIT_SOURCE_TIMESTAMP", "has_deal": False,
                   "last_scanned_id": 94744}
        fresh = {"status": "READY_ONE", "has_deal": True,
                 "last_scanned_id": 94744}
        scanner = unittest.mock.Mock(side_effect=[delayed, fresh])
        sleeper = unittest.mock.Mock()
        result = scan_with_source_wait(
            store, 94744, scanner=scanner, sleeper=sleeper,
        )
        self.assertEqual(result, fresh)
        self.assertEqual(scanner.call_count, 2)
        sleeper.assert_called_once_with(20)

    def test_dead_claim_is_archived_and_next_deal_unblocked(self):
        now = datetime.now(timezone.utc)
        s, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        s["pending"][0]["posted_at_utc"] = (now - timedelta(hours=2)).isoformat()
        s["pending"][1]["posted_at_utc"] = (now - timedelta(minutes=2)).isoformat()
        s["in_flight"] = {
            "id": 94744, "status": "CLAIMED", "run_id": "failed-504",
            "at": (now - timedelta(seconds=STALE_CLAIM_SECONDS + 60)).isoformat(),
        }
        store = FakeStore(s)
        with patch.dict(os.environ, {"JIRUM_REQUIRE_FRESH_POST": "true"}):
            with patch("gh_only.jirum_manual_queue.collect_since", return_value=[]):
                result = scan(store)
        self.assertEqual(result["status"], "READY_ONE")
        self.assertEqual([x["id"] for x in store.value["pending"]], [94745])
        self.assertIsNone(store.value["in_flight"])
        self.assertNotIn("94744", store.value["published"])
        audit = store.value["skipped_unverifiable"]["94744"]
        self.assertEqual(audit["status"], "PUBLISH_OUTCOME_UNKNOWN_NO_RETRY")
        self.assertTrue(audit["may_already_be_published"])
        self.assertEqual(audit["claimed_run_id"], "failed-504")

    def test_finished_writer_immediately_unblocks_recent_claim(self):
        now = datetime.now(timezone.utc)
        s, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        s["in_flight"] = {"id": 94744, "status": "CLAIMED",
                          "run_id": "123", "at": now.isoformat()}
        store = FakeStore(s)
        with patch("gh_only.jirum_manual_queue.claim_writer_finished", return_value=True):
            self.assertTrue(archive_abandoned_claim(store, reference=now))
        self.assertEqual([x["id"] for x in store.value["pending"]], [94745])
        self.assertIsNone(store.value["in_flight"])
        self.assertNotIn("94744", store.value["published"])

    def test_active_writer_never_unlocked_even_after_timeout(self):
        now = datetime.now(timezone.utc)
        s, _, _ = ingest(baseline(), [deal(94744)])
        s["in_flight"] = {"id": 94744, "status": "CLAIMED",
                          "run_id": "123", "at": (now - timedelta(hours=1)).isoformat()}
        store = FakeStore(s)
        with patch("gh_only.jirum_manual_queue.claim_writer_finished", return_value=False):
            self.assertFalse(archive_abandoned_claim(store, reference=now))

    def test_verified_receipt_retries_state_only_after_500(self):
        from gh_only.jirum_manual_queue import finish
        s, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        s["in_flight"] = {"id": 94744, "status": "CLAIMED",
                          "run_id": "123", "at": datetime.now(timezone.utc).isoformat()}
        store = FakeStore(s)
        original_write = store.write
        count = [0]
        def flaky(state, sha, message):
            count[0] += 1
            if count[0] == 1:
                raise RuntimeError("STATE_COMMIT_UNCERTAIN_NO_BLIND_RETRY")
            return original_write(state, sha, message)
        store.write = flaky
        url = "https://cafe.daangn.com/kupang-teuggaye/posts/example"
        finish(store, 94744, "123", {"status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                                     "post_url": url})
        self.assertEqual(count[0], 2)
        self.assertIsNone(store.value["in_flight"])
        self.assertEqual(store.value["published"]["94744"]["post_url"], url)
        self.assertEqual([r["id"] for r in store.value["pending"]], [94745])

    def test_recent_unknown_future_claims_are_never_auto_released(self):
        now = datetime.now(timezone.utc)
        for claimed in (now.isoformat(), "invalid",
                        (now + timedelta(minutes=3)).isoformat()):
            s, _, _ = ingest(baseline(), [deal(94744)])
            s["in_flight"] = {
                "id": 94744, "status": "CLAIMED", "run_id": "active", "at": claimed,
            }
            store = FakeStore(s)
            self.assertFalse(archive_abandoned_claim(store, reference=now))
            self.assertEqual(store.writes, [])
            self.assertIsNotNone(store.value["in_flight"])

    def test_claim_quarantine_is_idempotent_and_preserves_audit(self):
        now = datetime.now(timezone.utc)
        s, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        s["in_flight"] = {
            "id": 94744, "status": "REVIEW_REQUIRED", "run_id": "old-run",
            "at": (now - timedelta(hours=2)).isoformat(),
        }
        store = FakeStore(s)
        self.assertTrue(archive_abandoned_claim(store, reference=now))
        self.assertFalse(archive_abandoned_claim(store, reference=now))
        self.assertEqual(len(store.writes), 1)
        self.assertEqual([r["id"] for r in store.value["pending"]], [94745])
        validate_state(store.value)

    def test_read_retries_504_then_succeeds(self):
        state = baseline()
        encoded = base64.b64encode(json.dumps(state).encode()).decode()
        response = io.BytesIO(json.dumps({
            "type": "file", "sha": "sha-test", "content": encoded,
        }).encode())
        failure = error.HTTPError("https://api.github.com", 504, "Gateway Timeout", {}, None)
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "mw5114-tech/hotdeal-bot",
                                     "GH_STATE_TOKEN": "fake-test-token"}):
            with patch("gh_only.jirum_manual_queue.request.urlopen",
                       side_effect=[failure, response]) as opener:
                with patch("gh_only.jirum_manual_queue.time.sleep") as sleeper:
                    result, sha = GithubState().read()
        self.assertEqual(result, state)
        self.assertEqual(sha, "sha-test")
        self.assertEqual(opener.call_count, 2)
        sleeper.assert_called_once()

    def test_read_never_retries_404(self):
        failure = error.HTTPError("https://api.github.com", 404, "Not Found", {}, None)
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "mw5114-tech/hotdeal-bot",
                                     "GH_STATE_TOKEN": "fake-test-token"}):
            with patch("gh_only.jirum_manual_queue.request.urlopen",
                       side_effect=failure) as opener:
                with self.assertRaises(error.HTTPError):
                    GithubState().read()
        opener.assert_called_once()

    def test_ambiguous_put_checks_server_and_does_not_reissue_put(self):
        state = baseline()
        encoded = base64.b64encode(json.dumps(state).encode()).decode()
        response = io.BytesIO(json.dumps({
            "type": "file", "sha": "committed", "content": encoded,
        }).encode())
        failure = error.HTTPError("https://api.github.com", 504, "Gateway Timeout", {}, None)
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "mw5114-tech/hotdeal-bot",
                                     "GH_STATE_TOKEN": "fake-test-token"}):
            with patch("gh_only.jirum_manual_queue.request.urlopen",
                       side_effect=[failure, response]) as opener:
                GithubState().write(state, "sha-old", "checkpoint test")
        self.assertEqual([call.args[0].get_method() for call in opener.call_args_list],
                         ["PUT", "GET"])

    def test_unconfirmed_put_never_blindly_retries(self):
        state = baseline()
        different = baseline()
        different["last_scanned_id"] += 1
        encoded = base64.b64encode(json.dumps(different).encode()).decode()
        response = io.BytesIO(json.dumps({
            "type": "file", "sha": "different", "content": encoded,
        }).encode())
        failure = error.HTTPError("https://api.github.com", 500, "Server Error", {}, None)
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "mw5114-tech/hotdeal-bot",
                                     "GH_STATE_TOKEN": "fake-test-token"}):
            with patch("gh_only.jirum_manual_queue.request.urlopen",
                       side_effect=[failure, response]) as opener:
                with self.assertRaisesRegex(RuntimeError, "STATE_COMMIT_UNCERTAIN_NO_BLIND_RETRY"):
                    GithubState().write(state, "sha-old", "checkpoint test")
        self.assertEqual([call.args[0].get_method() for call in opener.call_args_list],
                         ["PUT", "GET"])

    def test_event_waits_for_public_source_then_uses_existing_fifo(self):
        store = FakeStore(baseline())
        visible = {'status': 'READY_ONE', 'has_deal': True, 'last_scanned_id': 94904}
        scanner = unittest.mock.Mock(side_effect=[
            {'status': 'NO_NEW_COUPANG_DEAL', 'has_deal': False, 'last_scanned_id': 94903},
            visible,
        ])
        sleeper = unittest.mock.Mock()
        self.assertEqual(scan_with_source_wait(store, 94904, scanner=scanner, sleeper=sleeper), visible)
        self.assertEqual(scanner.call_count, 2)
        sleeper.assert_called_once_with(20)
        self.assertEqual(store.writes, [])

    def test_public_source_wait_is_bounded_and_never_dispatches_or_posts(self):
        result = {'status': 'NO_NEW_COUPANG_DEAL', 'has_deal': False, 'last_scanned_id': 94903}
        scanner = unittest.mock.Mock(return_value=result)
        sleeper = unittest.mock.Mock()
        self.assertEqual(scan_with_source_wait(None, 94904, scanner=scanner, sleeper=sleeper), result)
        self.assertEqual(scanner.call_count, 4)
        self.assertEqual(sleeper.call_count, 3)

    def test_backup_or_review_locked_fifo_never_waits_for_source(self):
        for expected, result in (
            (0, {'status': 'NO_NEW_COUPANG_DEAL'}),
            (94904, {'status': 'REVIEW_REQUIRED'}),
            (94904, {'status': 'NO_NEW_COUPANG_DEAL', 'last_scanned_id': 94904}),
        ):
            scanner = unittest.mock.Mock(return_value=result)
            sleeper = unittest.mock.Mock()
            self.assertEqual(scan_with_source_wait(None, expected, scanner=scanner, sleeper=sleeper), result)
            scanner.assert_called_once_with(None)
            sleeper.assert_not_called()

    def test_schedule_trigger_runs_only_on_main_first_attempt(self):
        for event in ("schedule", "workflow_dispatch", "push"):
            with self.subTest(event=event), patch.dict(os.environ, {
                "GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main",
                "GITHUB_RUN_ATTEMPT": "1", "GITHUB_EVENT_NAME": event,
            }):
                check_run_trigger()

    def test_duplicate_or_untrusted_scheduled_events_are_blocked(self):
        baseline_vars = {
            "GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_EVENT_NAME": "schedule",
        }
        for key, bad_value in (
            ("GITHUB_ACTIONS", "false"),
            ("GITHUB_REF", "refs/heads/test"),
            ("GITHUB_RUN_ATTEMPT", "2"),
            ("GITHUB_EVENT_NAME", "pull_request"),
        ):
            with self.subTest(key=key), patch.dict(os.environ, {**baseline_vars, key: bad_value}):
                with self.assertRaisesRegex(RuntimeError, "NOT_MAIN_FIRST_ATTEMPT"):
                    check_run_trigger()

    def test_drain_publishes_all_three_in_fifo_order(self):
        state, _, _ = ingest(baseline(), [deal(94746), deal(94745), deal(94744)])
        store = FakeStore(state)
        submitted = []

        def publish(article):
            submitted.append(article["source_id"])
            return {
                "status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                "post_url": f"https://cafe.daangn.com/posts/{article['source_id']}",
                "submit_attempted": True,
            }

        with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-drain"}), \
                patch("gh_only.jirum_manual_queue.build_next",
                      side_effect=lambda st: {"source_id": st["pending"][0]["id"]}), \
                patch("gh_only.jirum_manual_publisher.publish_one",
                      side_effect=publish):
            code = publish_pending(store, drain=True, clock=lambda: 0)

        self.assertEqual(code, 0)
        self.assertEqual(submitted, [94744, 94745, 94746])
        self.assertEqual(store.value["pending"], [])
        self.assertIsNone(store.value["in_flight"])
        self.assertTrue(all(store.value["published"][str(i)]["status"]
                            == "PUBLISHED_VERIFIED" for i in submitted))
        self.assertEqual(len(store.writes), 6)  # claim + finish per item

    def test_editor_redirect_pauses_only_channel_and_recovers_fifo_after_cooldown(self):
        from gh_only.jirum_manual_queue import editor_access_block, EDITOR_ACCESS_COOLDOWN_SECONDS
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(initial)
        fail = {"status": "ABORTED_BEFORE_SUBMIT", "submit_attempted": False,
                "failure_stage": "OPEN_DAANGN_PAGE",
                "error_reason": "DAANGN_EDITOR_REDIRECTED_TO_CAFE", "http_status": 200}
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "editor-fail",
                                     "JIRUM_REQUIRE_FRESH_POST": "false",
                                     "JIRUM_REQUIRE_OFFICIAL_PARTNERS_LINK": "false",
                                     "DAANGN_BUSAN_CAFE_MODE": "false"}), \
             patch("gh_only.jirum_manual_queue.build_next",
                   side_effect=lambda st: {"source_id": st["pending"][0]["id"]}) as build, \
             patch("gh_only.jirum_manual_publisher.publish_one", return_value=fail) as pub:
            self.assertEqual(publish_pending(store, drain=True), 2)
            self.assertEqual(publish_pending(store, drain=True), 0)
            pub.assert_called_once()
            build.assert_called_once()
            with patch("gh_only.jirum_manual_queue.collect_since", return_value=[deal(94746)]):
                result = scan(store)
            self.assertEqual(result["status"], "EDITOR_ACCESS_PAUSED")
            self.assertFalse(result["has_deal"])
        self.assertIsNone(store.value["in_flight"])
        self.assertEqual([x["id"] for x in store.value["pending"]], [94744, 94745, 94746])
        self.assertIsNotNone(editor_access_block(store.value))
        self.assertIsNone(editor_access_block(baseline()))
        store.value["editor_access_block"]["detected_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=EDITOR_ACCESS_COOLDOWN_SECONDS + 1)
        ).isoformat()
        self.assertIsNone(editor_access_block(store.value))
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "editor-recovered",
                                     "JIRUM_REQUIRE_FRESH_POST": "false",
                                     "DAANGN_BUSAN_CAFE_MODE": "false"}), \
             patch("gh_only.jirum_manual_queue.build_next",
                   return_value={"source_id": 94744}), \
             patch("gh_only.jirum_manual_publisher.publish_one", return_value={
                 "status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                 "submit_attempted": True, "post_url": "https://cafe.daangn.com/posts/94744"}):
            self.assertEqual(publish_pending(store), 0)
        self.assertNotIn("editor_access_block", store.value)
        self.assertEqual([x["id"] for x in store.value["pending"]], [94745, 94746])

    def test_editor_access_block_never_classifies_uncertain_submit(self):
        from gh_only.jirum_manual_queue import editor_access_failure
        outcome = {"status": "ABORTED_BEFORE_SUBMIT", "submit_attempted": True,
                   "failure_stage": "OPEN_DAANGN_PAGE",
                   "error_reason": "DAANGN_EDITOR_ACCESS_DENIED"}
        self.assertIsNone(editor_access_failure(outcome))
        outcome["submit_attempted"] = False
        outcome["failure_stage"] = "VERIFY_PUBLISHED_POST"
        self.assertIsNone(editor_access_failure(outcome))

    def test_drain_stops_after_pre_submit_failure_no_infinite_retries(self):
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745), deal(94746)])
        store = FakeStore(state)
        seen = []

        def publish(article):
            seen.append(article["source_id"])
            return {"status": "ABORTED_BEFORE_SUBMIT", "submit_attempted": False}

        with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-fail"}), \
                patch("gh_only.jirum_manual_queue.build_next",
                      side_effect=lambda st: {"source_id": st["pending"][0]["id"]}), \
                patch("gh_only.jirum_manual_publisher.publish_one",
                      side_effect=publish):
            code = publish_pending(store, drain=True, clock=lambda: 0)

        self.assertEqual(code, 2)
        self.assertEqual(seen, [94744])
        self.assertEqual([x["id"] for x in store.value["pending"]],
                         [94744, 94745, 94746])
        self.assertIsNone(store.value["in_flight"])

    def test_drain_uncertain_post_locks_queue_instead_of_replaying(self):
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(state)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-uncertain"}), \
                patch("gh_only.jirum_manual_queue.build_next",
                      side_effect=lambda st: {"source_id": st["pending"][0]["id"]}), \
                patch("gh_only.jirum_manual_publisher.publish_one",
                      return_value={"status": "PUBLISH_UNCERTAIN_DO_NOT_RETRY",
                                    "submit_attempted": True}) as publish:
            code = publish_pending(store, drain=True, clock=lambda: 0)

        self.assertEqual(code, 2)
        self.assertEqual(publish.call_count, 1)
        self.assertEqual(store.value["in_flight"]["status"], "REVIEW_REQUIRED")
        self.assertEqual([x["id"] for x in store.value["pending"]], [94744, 94745])

    def test_drain_yields_safely_before_next_item_at_time_budget(self):
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745), deal(94746)])
        store = FakeStore(state)
        clock_values = iter([0, 700])
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-budget"}), \
                patch("gh_only.jirum_manual_queue.build_next",
                      side_effect=lambda st: {"source_id": st["pending"][0]["id"]}), \
                patch("gh_only.jirum_manual_publisher.publish_one",
                      return_value={"status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                                    "post_url": "https://cafe.daangn.com/posts/94744",
                                    "submit_attempted": True}) as publish:
            code = publish_pending(store, drain=True, clock=lambda: next(clock_values))

        self.assertEqual(code, 0)
        self.assertEqual(publish.call_count, 1)
        self.assertEqual([x["id"] for x in store.value["pending"]], [94745, 94746])
        self.assertEqual(store.value["published"]["94744"]["status"], "PUBLISHED_VERIFIED")

    def test_single_publish_command_still_posts_only_one(self):
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(state)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-one"}), \
                patch("gh_only.jirum_manual_queue.build_next",
                      side_effect=lambda st: {"source_id": st["pending"][0]["id"]}), \
                patch("gh_only.jirum_manual_publisher.publish_one",
                      return_value={"status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                                    "post_url": "https://cafe.daangn.com/posts/94744",
                                    "submit_attempted": True}) as publish:
            code = publish_pending(store, drain=False, clock=lambda: 0)
        self.assertEqual(code, 0)
        self.assertEqual(publish.call_count, 1)
        self.assertEqual([x["id"] for x in store.value["pending"]], [94745])

    def test_drain_empty_queue_does_not_touch_publisher(self):
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-empty"}), \
                patch("gh_only.jirum_manual_queue.build_next") as build:
            code = publish_pending(FakeStore(baseline()), drain=True, clock=lambda: 0)
        self.assertEqual(code, 0)
        build.assert_not_called()

    def test_expired_kakao_secret_blocks_reruns_without_browsers(self):
        state, _, _ = ingest(baseline(), [deal(94744)])
        with patch.dict(os.environ, {
            "KAKAO_DEV_STORAGE_STATE_JSON": "expired-session-test-value"
        }):
            state["kakao_auth_block"] = {
                "reason": "KAKAO_LOGIN_EXPIRED", "source_id": 94744,
                "detected_at": "2026-11-02T03:00:00Z",
                "secret_fingerprint": kakao_secret_fingerprint(),
            }
            store = FakeStore(state)
            with patch("gh_only.jirum_manual_queue.collect_since",
                       return_value=[deal(94745)]):
                status = scan(store)
        self.assertEqual(status["status"], "KAKAO_REAUTH_REQUIRED")
        self.assertFalse(status["has_deal"])
        self.assertEqual(status["pending"], 2)
        self.assertEqual(store.value["last_scanned_id"], 94745)
        self.assertEqual(len(store.writes), 1)
        self.assertIsNone(store.value["in_flight"])
        self.assertNotIn("expired-session-test-value", json.dumps(store.value))

    def test_new_secret_unblocks_fifo_and_preserves_queued_posts(self):
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        with patch.dict(os.environ, {
            "KAKAO_DEV_STORAGE_STATE_JSON": "old-kakao-secret"
        }):
            state["kakao_auth_block"] = {
                "reason": "KAKAO_LOGIN_EXPIRED", "source_id": 94744,
                "detected_at": "2026-11-02T03:00:00Z",
                "secret_fingerprint": kakao_secret_fingerprint(),
            }
        store = FakeStore(state)
        with patch.dict(os.environ, {
            "KAKAO_DEV_STORAGE_STATE_JSON": "new-kakao-secret"
        }), patch("gh_only.jirum_manual_queue.collect_since", return_value=[]):
            status = scan(store)
        self.assertEqual(status["status"], "READY_ONE")
        self.assertTrue(status["has_deal"])
        self.assertNotIn("kakao_auth_block", store.value)
        self.assertEqual([r["id"] for r in store.value["pending"]], [94744, 94745])
        self.assertEqual(len(store.writes), 1)

    def test_kakao_login_expiry_failure_is_checkpointed_without_claim(self):
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(state)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "drafts.json").write_text(json.dumps({
                "drafts": [{"kakao_status": "KAKAO_LOGIN_EXPIRED"}]
            }), encoding="utf-8")
            with patch.dict(os.environ, {
                "GITHUB_RUN_ID": "run-expired",
                "KAKAO_DEV_STORAGE_STATE_JSON": "expired-secret",
            }), patch("gh_only.jirum_manual_queue.DRAFT_DIR", folder), \
                    patch("gh_only.jirum_manual_queue.build_next",
                          side_effect=RuntimeError("POST_EVIDENCE_NOT_READY")), \
                    patch("gh_only.jirum_manual_publisher.publish_one") as publish:
                result = publish_pending(store, drain=True, clock=lambda: 0)
                self.assertEqual(
                    store.value["kakao_auth_block"]["secret_fingerprint"],
                    kakao_secret_fingerprint(),
                )
            self.assertEqual(result, 2)
            publish.assert_not_called()
        self.assertEqual([r["id"] for r in store.value["pending"]], [94744, 94745])
        self.assertIsNone(store.value["in_flight"])
        self.assertEqual(len(store.writes), 1)
        self.assertEqual(store.value["kakao_auth_block"]["reason"], "KAKAO_LOGIN_EXPIRED")

    def test_nonlogin_evidence_failure_never_disables_future_runs(self):
        state, _, _ = ingest(baseline(), [deal(94744)])
        store = FakeStore(state)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "drafts.json").write_text(json.dumps({
                "drafts": [{"kakao_status": "KAKAO_METADATA_READ",
                            "photo": {"status": "IMAGE_INVALID"}}]
            }), encoding="utf-8")
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-bad-photo"}), \
                    patch("gh_only.jirum_manual_queue.DRAFT_DIR", folder), \
                    patch("gh_only.jirum_manual_queue.build_next",
                          side_effect=RuntimeError("POST_EVIDENCE_NOT_READY")):
                with self.assertRaisesRegex(RuntimeError, "POST_EVIDENCE_NOT_READY"):
                    publish_pending(store, drain=True, clock=lambda: 0)
        self.assertNotIn("kakao_auth_block", store.value)
        self.assertEqual(store.writes, [])

    def test_corrupt_kakao_block_rejected(self):
        s = baseline()
        s["kakao_auth_block"] = {
            "reason": "KAKAO_LOGIN_EXPIRED",
            "source_id": 94744,
            "detected_at": "now",
            "secret_fingerprint": "fake",
        }
        with self.assertRaisesRegex(ValueError, "INVALID_KAKAO_AUTH_BLOCK"):
            validate_state(s)

    def test_expire_archive_preserves_old_and_unknown_posts(self):
        reference = datetime(2026, 11, 2, 4, 0, tzinfo=timezone.utc)
        s, _, _ = ingest(baseline(), [deal(94744),deal(94745),deal(94746),deal(94747)])
        s["pending"][0]["posted_at_utc"] = (reference - timedelta(hours=4)).isoformat()
        s["pending"][1]["posted_at_utc"] = None
        s["pending"][2]["posted_at_utc"] = (reference + timedelta(hours=2)).isoformat()
        s["pending"][3]["posted_at_utc"] = (reference - timedelta(minutes=5)).isoformat()
        out, expired = expire_pending(s, reference=reference)
        self.assertEqual(expired, 3)
        self.assertEqual([x["id"] for x in out["pending"]], [94747])
        self.assertEqual(out["skipped_expired"]["94744"]["status"],
                         "DEAL_OVER_60_MINUTES_OLD")
        self.assertEqual(out["skipped_expired"]["94745"]["status"], "POSTED_AT_UNKNOWN")
        self.assertEqual(out["skipped_expired"]["94746"]["status"], "POSTED_AT_IN_FUTURE")
        self.assertNotIn("skipped_expired", s)
        self.assertEqual(len(s["pending"]), 4)
        validate_state(out)

    def test_lowchart_scan_backfills_latest_and_removes_old_kakao_lock(self):
        now = datetime.now(timezone.utc)
        s, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        with patch.dict(os.environ, {"KAKAO_DEV_STORAGE_STATE_JSON": "old-value"}):
            s["kakao_auth_block"] = {
                "reason":"KAKAO_LOGIN_EXPIRED", "source_id":94744,
                "detected_at":now.isoformat(),
                "secret_fingerprint":kakao_secret_fingerprint(),
            }
        store = FakeStore(s)
        recent = {**deal(94745), "posted_at_utc": now.isoformat()}
        with patch.dict(os.environ, {
            "JIRUM_IMAGE_SOURCE":"lowchart", "JIRUM_REQUIRE_FRESH_POST":"true"
        }), patch("gh_only.jirum_manual_queue.collect_since", return_value=[]), \
                patch("gh_only.jirum_manual_queue.enrich_posts", return_value=[recent]):
            res = scan(store, latest_fetch=lambda: "<div>public</div>")
        self.assertTrue(res["has_deal"])
        self.assertEqual(res["source_id"], 94745)
        self.assertEqual(res["expired_without_post"], 1)
        self.assertNotIn("kakao_auth_block", store.value)
        self.assertEqual(store.value["skipped_expired"]["94744"]["status"],
                         "POSTED_AT_UNKNOWN")
        self.assertEqual(store.value["pending"][0]["posted_at_utc"], now.isoformat())
        self.assertEqual(len(store.writes), 1)

    def test_freshness_enforcement_does_not_post_untimed_legacy(self):
        now = datetime.now(timezone.utc)
        s, _, _ = ingest(baseline(), [deal(94744),deal(94745)])
        s["pending"][1]["posted_at_utc"] = now.isoformat()
        store = FakeStore(s)
        with patch.dict(os.environ, {
            "GITHUB_RUN_ID":"fresh-test",
            "JIRUM_REQUIRE_FRESH_POST":"true",
        }), patch("gh_only.jirum_manual_queue.build_next",
                  side_effect=lambda state: {"source_id":state["pending"][0]["id"]}), \
                patch("gh_only.jirum_manual_publisher.publish_one",
                      return_value={"status":"POST_PUBLISHED_AND_FORMAT_VERIFIED",
                                    "post_url":"https://cafe.daangn.com/posts/94745",
                                    "submit_attempted":True}) as pub:
            self.assertEqual(publish_pending(store, drain=True, clock=lambda:0),0)
        self.assertEqual(pub.call_count,1)
        self.assertIn("94744",store.value["skipped_expired"])
        self.assertEqual(store.value["published"]["94745"]["status"],"PUBLISHED_VERIFIED")
        self.assertIsNone(store.value["in_flight"])

    def test_freshness_boundaries_and_missing_timezone_are_rejected(self):
        now = datetime(2026,11,2,4,0,tzinfo=timezone.utc)
        self.assertEqual(freshness_status({
            "posted_at_utc":(now-timedelta(minutes=59)).isoformat()
        },reference=now),"FRESH")
        self.assertEqual(freshness_status({
            "posted_at_utc":(now-timedelta(minutes=61)).isoformat()
        },reference=now),"DEAL_OVER_60_MINUTES_OLD")
        self.assertEqual(freshness_status({
            "posted_at_utc":"2026-11-02T04:00:00"
        },reference=now),"POSTED_AT_UNKNOWN")

    def test_image_skip_waits_for_stale_reads_then_publishes_next_only_once(self):
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        class LaggingImageSkipStore(FakeStore):
            def __init__(self, value):
                super().__init__(value)
                self.old = None
                self.remaining = 0
            def write(self, state, sha, message):
                before = copy.deepcopy(self.value)
                super().write(state, sha, message)
                if "archive unverifiable Lowchart" in message:
                    self.old = before
                    self.remaining = 2
            def read(self):
                if self.remaining:
                    self.remaining -= 1
                    return copy.deepcopy(self.old), "sha-test"
                return super().read()
        store = LaggingImageSkipStore(initial)
        built = []
        def build(current):
            sid = current["pending"][0]["id"]
            built.append(sid)
            if sid == 94744:
                raise RuntimeError("POST_EVIDENCE_NOT_READY")
            return {"source_id": sid}
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "image-lag",
                                      "JIRUM_IMAGE_SOURCE": "lowchart",
                                      "DAANGN_BUSAN_CAFE_MODE": "false",
                                      "JIRUM_REQUIRE_FRESH_POST": "false"}), \
             patch("gh_only.jirum_manual_queue.permanent_lowchart_failure",
                   return_value="LOWCHART_ITEM_PAGE_NOT_FOUND"), \
             patch("gh_only.jirum_manual_queue.build_next", side_effect=build), \
             patch("gh_only.jirum_manual_queue.time.sleep") as sleep, \
             patch("gh_only.jirum_manual_publisher.publish_one", return_value={
                 "status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                 "post_url": "https://cafe.daangn.com/posts/94745",
                 "submit_attempted": True}) as publish:
            self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
        self.assertEqual(built, [94744, 94745])
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(len(store.writes), 3)
        self.assertEqual(store.value["pending"], [])
        self.assertIn("94744", store.value["skipped_unverifiable"])
        self.assertIn("94745", store.value["published"])
        publish.assert_called_once()

    def test_image_skip_idempotent_and_conflict_fails_closed(self):
        from gh_only.jirum_manual_queue import archive_unverifiable
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(initial)
        first = archive_unverifiable(store, 94744, "LOWCHART_ITEM_PAGE_NOT_FOUND")
        second = archive_unverifiable(store, 94744, "LOWCHART_ITEM_PAGE_NOT_FOUND")
        self.assertEqual(first, second)
        self.assertEqual(len(store.writes), 1)
        with self.assertRaisesRegex(RuntimeError, "IMAGE_SKIP_CHECKPOINT_CONFLICT"):
            archive_unverifiable(store, 94744, "PHOTO_EVIDENCE_UNAVAILABLE")
        self.assertEqual([row["id"] for row in store.value["pending"]], [94745])

    def test_image_skip_visibility_timeout_never_repeats_write_or_publishes(self):
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        class NeverVisible(FakeStore):
            def read(self):
                return copy.deepcopy(initial), "sha-test"
        store = NeverVisible(initial)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "image-timeout",
                                      "JIRUM_IMAGE_SOURCE": "lowchart",
                                      "DAANGN_BUSAN_CAFE_MODE": "false",
                                      "JIRUM_REQUIRE_FRESH_POST": "false"}), \
             patch("gh_only.jirum_manual_queue.permanent_lowchart_failure",
                   return_value="LOWCHART_ITEM_PAGE_NOT_FOUND"), \
             patch("gh_only.jirum_manual_queue.build_next",
                   side_effect=RuntimeError("POST_EVIDENCE_NOT_READY")) as build, \
             patch("gh_only.jirum_manual_queue.time.sleep"), \
             patch("gh_only.jirum_manual_publisher.publish_one") as publish:
            with self.assertRaisesRegex(RuntimeError, "IMAGE_SKIP_CHECKPOINT_NOT_YET_VISIBLE"):
                publish_pending(store, drain=True, clock=lambda: 0)
        self.assertEqual(len(store.writes), 1)
        build.assert_called_once()
        publish.assert_not_called()

    def test_unverifiable_lowchart_photo_skips_only_bad_deal(self):
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(state)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "drafts.json").write_text(json.dumps({
                "drafts": [{"image_metadata_status":
                            "LOWCHART_TELEGRAM_TITLE_MISMATCH"}]
            }), encoding="utf-8")
            def build(current):
                if current["pending"][0]["id"] == 94744:
                    raise RuntimeError("POST_EVIDENCE_NOT_READY")
                return {"source_id": current["pending"][0]["id"]}
            with patch.dict(os.environ, {
                "GITHUB_RUN_ID":"skip-unverifiable",
                "JIRUM_IMAGE_SOURCE":"lowchart",
            }), patch("gh_only.jirum_manual_queue.DRAFT_DIR", folder), \
                    patch("gh_only.jirum_manual_queue.build_next", side_effect=build), \
                    patch("gh_only.jirum_manual_publisher.publish_one",
                          return_value={"status":"POST_PUBLISHED_AND_FORMAT_VERIFIED",
                                        "submit_attempted":True,
                                        "post_url":"https://cafe.daangn.com/posts/94745"}) as publisher:
                self.assertEqual(publish_pending(store, drain=True, clock=lambda:0),0)
        self.assertIn("94744", store.value["skipped_unverifiable"])
        self.assertEqual(store.value["published"]["94745"]["status"],"PUBLISHED_VERIFIED")
        self.assertIsNone(store.value["in_flight"])
        self.assertEqual(store.value["pending"],[])
        publisher.assert_called_once()

    def test_lowchart_transport_error_is_audited_and_next_item_publishes(self):
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(state)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "drafts.json").write_text(json.dumps({
                "drafts": [{
                    "product_identity": {"status": "EXACT_ITEM_IDENTIFIED"},
                    "image_metadata_status": "LOWCHART_IMAGE_PAGE_REQUEST_ERROR",
                    "photo": {"status": "NO_MATCHING_PRODUCT_IMAGE"},
                }]
            }), encoding="utf-8")
            def build(current):
                if current["pending"][0]["id"] == 94744:
                    raise RuntimeError("POST_EVIDENCE_NOT_READY")
                return {"source_id": current["pending"][0]["id"]}
            with (patch.dict(os.environ, {
                    "GITHUB_RUN_ID": "skip-image-error",
                    "JIRUM_IMAGE_SOURCE": "lowchart"}),
                  patch("gh_only.jirum_manual_queue.DRAFT_DIR", folder),
                  patch("gh_only.jirum_manual_queue.build_next", side_effect=build),
                  patch("gh_only.jirum_manual_publisher.publish_one", return_value={
                      "status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                      "submit_attempted": True,
                      "post_url": "https://cafe.daangn.com/posts/94745",
                  }) as publisher):
                self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
        self.assertEqual(store.value["skipped_unverifiable"]["94744"]["status"],
                         "PHOTO_EVIDENCE_UNAVAILABLE")
        self.assertEqual(store.value["published"]["94745"]["status"],
                         "PUBLISHED_VERIFIED")
        self.assertEqual(store.value["pending"], [])
        publisher.assert_called_once()

    def test_lowchart_transient_photo_retry_then_archive(self):
        state, _, _ = ingest(baseline(), [deal(94744)])
        store = FakeStore(state)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "drafts.json").write_text(json.dumps({
                "drafts": [{
                    "product_identity": {"status": "EXACT_ITEM_IDENTIFIED"},
                    "image_metadata_status": "LOWCHART_IMAGE_PAGE_REQUEST_ERROR",
                    "photo": {"status": "NO_MATCHING_PRODUCT_IMAGE"},
                }]
            }), encoding="utf-8")
            with (patch.dict(os.environ, {
                    "GITHUB_RUN_ID": "retry-photo",
                    "JIRUM_IMAGE_SOURCE": "lowchart",
                    "DAANGN_LOWCHART_TRANSIENT_RETRY_ONCE": "true"}),
                  patch("gh_only.jirum_manual_queue.DRAFT_DIR", folder),
                  patch("gh_only.jirum_manual_queue.build_next",
                        side_effect=RuntimeError("POST_EVIDENCE_NOT_READY"))):
                self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
                self.assertEqual(store.value["pending"][0]["id"], 94744)
                self.assertEqual(store.value["pending"][0]["photo_prepare_failure_count"], 1)
                self.assertNotIn("94744", store.value.get("skipped_unverifiable", {}))
                self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
        self.assertEqual(store.value["pending"], [])
        self.assertEqual(store.value["skipped_unverifiable"]["94744"]["status"],
                         "PHOTO_EVIDENCE_UNAVAILABLE")
        self.assertIsNone(store.value["in_flight"])

    def test_lowchart_transient_photo_retry_recovers_without_duplicate(self):
        state, _, _ = ingest(baseline(), [deal(94744)])
        store = FakeStore(state)
        attempts = [0]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "drafts.json").write_text(json.dumps({
                "drafts": [{
                    "product_identity": {"status": "EXACT_ITEM_IDENTIFIED"},
                    "image_metadata_status": "LOWCHART_IMAGE_PAGE_REQUEST_ERROR",
                    "photo": {"status": "NO_MATCHING_PRODUCT_IMAGE"},
                }]
            }), encoding="utf-8")
            def prepare(_state):
                attempts[0] += 1
                if attempts[0] == 1:
                    raise RuntimeError("POST_EVIDENCE_NOT_READY")
                return {"source_id": 94744}
            with (patch.dict(os.environ, {
                    "GITHUB_RUN_ID": "retry-photo-recovered",
                    "JIRUM_IMAGE_SOURCE": "lowchart",
                    "DAANGN_LOWCHART_TRANSIENT_RETRY_ONCE": "true"}),
                  patch("gh_only.jirum_manual_queue.DRAFT_DIR", folder),
                  patch("gh_only.jirum_manual_queue.build_next", side_effect=prepare),
                  patch("gh_only.jirum_manual_publisher.publish_one",
                        return_value={"status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                                      "submit_attempted": True,
                                      "post_url": "https://cafe.daangn.com/posts/94744"}) as publisher):
                self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
                self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
        self.assertEqual(attempts[0], 2)
        self.assertEqual(store.value["published"]["94744"]["status"], "PUBLISHED_VERIFIED")
        self.assertNotIn("94744", store.value.get("skipped_unverifiable", {}))
        self.assertEqual(store.value["pending"], [])
        publisher.assert_called_once()

    def test_original_photo_candidate_is_saved_with_queued_item(self):
        source = deal(94744)
        source["image_provenance"] = "telegram_attached_photo"
        source["image_url_candidate"] = "https://cdn4.telesco.pe/file/source.jpg"
        state, _, _ = ingest(baseline(), [source])
        self.assertEqual(state["pending"][0]["image_provenance"],
                         "telegram_attached_photo")
        self.assertEqual(state["pending"][0]["image_url_candidate"],
                         "https://cdn4.telesco.pe/file/source.jpg")

    def test_lowchart_photo_passes_real_pre_submit_draft_verifier(self):
        from gh_only.daangn_editor_probe import read_one_draft
        from gh_only.jirum_manual_queue import validate_draft
        from gh_only.test_daangn_editor_probe import DaangnEditorOfflineTests
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            report = DaangnEditorOfflineTests()._make_draft(folder)
            row = report["drafts"][0]
            old = folder / row["photo"]["saved_name"]
            row["photo"]["saved_name"] = "jirum_94717_lowchart_photo.jpg"
            old.rename(folder / row["photo"]["saved_name"])
            row.update({
                "image_product_match":True,
                "image_source":"lowchart_exact_item_public_page",
                "image_exact_item_page_verified":True,
                "lowchart_title_verified":True,
                "lowchart_product_title":"휘카레 셰프 오리지널 소스 순한맛",
                "product_name_source":"lowchart_exact_item_page",
                "kakao_product_match":False,
                "product_identity":{
                    "status":"EXACT_ITEM_IDENTIFIED",
                    "product_id":"9217210892","item_id":"27232840915",
                },
            })
            # The genuine Deal1 pre-submit validator must pass without any
            # source-price boilerplate; exact link product checks still apply.
            row["product_identity"]["url_kind"] = "deal1_product"
            row["product_identity"]["store_price_krw"] = 12050
            row["caption"]["sale_price_krw"] = 12050
            row["caption"]["product_name"] = "휘카레 셰프 오리지널 소스 순한맛"
            (folder / "drafts.json").write_text(
                json.dumps(report, ensure_ascii=False), encoding="utf-8"
            )
            with patch.dict(os.environ, {
                "JIRUM_IMAGE_SOURCE":"lowchart",
                "COUPANG_PARTNER_LPTAG":"AF9668915"
            }):
                out = validate_draft(folder, 94717)
            self.assertEqual(out["source_id"],94717)
            self.assertEqual(out["image"].name,"jirum_94717_lowchart_photo.jpg")
            self.assertEqual(out["product_id"],"9217210892")

    def test_unverified_lowchart_name_blocks_even_with_source_photo(self):
        from gh_only.jirum_manual_queue import validate_draft, permanent_lowchart_failure
        from gh_only.test_daangn_editor_probe import DaangnEditorOfflineTests
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            report = DaangnEditorOfflineTests()._make_draft(folder)
            row = report["drafts"][0]
            row.update({
                "product_identity": {"status": "EXACT_ITEM_IDENTIFIED",
                                     "product_id": "9217210892", "item_id": "27232840915"},
                "image_source": "telegram_attached_photo",
                "source_photo_verified": True,
                "image_product_match": False,
                "lowchart_title_verified": False,
                "product_name_source": "unverified_fallback",
                "photo": {"status": "IMAGE_SAVED",
                          "saved_name": "jirum_94717_telegram_source_photo.jpg",
                          "image_source": "telegram_attached_photo"},
            })
            (folder / "jirum_94717_kakao_og.jpg").rename(
                folder / "jirum_94717_telegram_source_photo.jpg")
            (folder / "drafts.json").write_text(
                json.dumps(report, ensure_ascii=False), encoding="utf-8")
            with patch.dict(os.environ, {
                "JIRUM_IMAGE_SOURCE": "lowchart",
                "COUPANG_PARTNER_LPTAG": "AF9668915",
            }):
                with self.assertRaisesRegex(RuntimeError, "POST_EVIDENCE_NOT_READY"):
                    validate_draft(folder, 94717)
                self.assertEqual(permanent_lowchart_failure(folder),
                                 "LOWCHART_TITLE_UNVERIFIED")

    def test_fifo_and_non_coupang_filter(self):
        state, n, ignored = ingest(baseline(), [
            deal(94747), deal(94745, "external"), deal(94746),
            deal(94744, "external")
        ])
        self.assertEqual(n, 2)
        self.assertEqual(ignored, 2)
        self.assertEqual([x["id"] for x in state["pending"]], [94746, 94747])
        self.assertEqual(state["last_scanned_id"], 94747)

    def test_no_new_messages_no_publish(self):
        store = FakeStore(baseline())
        with patch("gh_only.jirum_manual_queue.collect_since", return_value=[]):
            result = scan(store)
        self.assertEqual(result["status"], "NO_NEW_COUPANG_DEAL")
        self.assertFalse(result["has_deal"])
        self.assertEqual(store.writes, [])

    def test_external_only_advances_watermark_without_post(self):
        st, count, ignored = ingest(baseline(), [deal(94744, "external")])
        self.assertEqual((count, ignored), (0, 1))
        self.assertEqual(st["pending"], [])
        self.assertEqual(st["last_scanned_id"], 94744)

    def test_coupang_backlog_oldest_first_one_at_a_time(self):
        st, _, _ = ingest(baseline(), [deal(94744), deal(94745), deal(94746)])
        store = FakeStore(st)
        store.value["in_flight"] = {
            "id": 94744, "status": "CLAIMED",
            "run_id": "run1", "at": "now",
        }
        finish(store, 94744, "run1", {
            "status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
            "post_url": "https://cafe.daangn.com/i-gagyeog-mos-c/posts/posted44",
        })
        self.assertEqual([x["id"] for x in store.value["pending"]], [94745, 94746])
        self.assertEqual(store.value["published"]["94744"]["status"], "PUBLISHED_VERIFIED")
        self.assertIsNone(store.value["in_flight"])
        with patch("gh_only.jirum_manual_queue.collect_since", return_value=[]):
            result = scan(store)
        self.assertEqual(result["source_id"], 94745)
        self.assertEqual(result["pending"], 2)

    def test_unverified_after_attempt_blocks_all_future_work(self):
        state, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        state["in_flight"] = {"id": 94744, "status": "CLAIMED", "run_id": "run9", "at": "now"}
        store = FakeStore(state)
        finish(store, 94744, "run9", {
            "status": "PUBLISH_UNCERTAIN_DO_NOT_RETRY",
            "submit_attempted": True,
        })
        self.assertEqual(store.value["in_flight"]["status"], "REVIEW_REQUIRED")
        self.assertEqual(store.value["pending"][0]["id"], 94744)
        with patch("gh_only.jirum_manual_queue.collect_since") as fetch:
            result = scan(store)
        fetch.assert_not_called()
        self.assertFalse(result["has_deal"])

    def test_aborted_before_submit_retries_same_head_only(self):
        st, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        st["in_flight"] = {"id": 94744, "status": "CLAIMED", "run_id": "run10", "at": "now"}
        store = FakeStore(st)
        finish(store, 94744, "run10", {
            "status": "ABORTED_BEFORE_SUBMIT", "submit_attempted": False,
        })
        self.assertIsNone(store.value["in_flight"])
        self.assertEqual([r["id"] for r in store.value["pending"]], [94744, 94745])
        with patch("gh_only.jirum_manual_queue.collect_since", return_value=[]):
            result = scan(store)
        self.assertEqual(result["source_id"], 94744)

    def test_do_not_reprocess_already_published_id(self):
        st, n, _ = ingest(baseline(), [deal(94743), deal(94744)])
        self.assertEqual(n, 1)
        st2, n2, _ = ingest(st, [deal(94743), deal(94744)])
        self.assertEqual(n2, 0)
        self.assertEqual([x["id"] for x in st2["pending"]], [94744])

    def test_contradictory_in_flight_and_published_is_rejected(self):
        st, _, _ = ingest(baseline(), [deal(94744)])
        st["published"]["94744"] = {"status": "PUBLISHED_VERIFIED"}
        with self.assertRaisesRegex(ValueError, "PUBLISHED_ITEM_STILL_QUEUED"):
            validate_state(st)

    def test_collect_since_reads_older_pages_without_skipping_backlog(self):
        lookup = {
            "latest": [deal(94749), deal(94750)],
            "older94749": [deal(94746), deal(94747), deal(94748)],
            "older94746": [deal(94742), deal(94743), deal(94744), deal(94745)],
        }
        with patch("gh_only.jirum_manual_queue.enrich_posts",
                   side_effect=lambda html, max_posts: lookup[html]):
            pages = collect_since(94743, latest_fetch=lambda: "latest",
                                  before_fetch=lambda x: "older" + str(x))
        self.assertEqual([x["source_message_id"] for x in pages],
                         [94744, 94745, 94746, 94747, 94748, 94749, 94750])

    def test_history_not_complete_is_error_not_skipped(self):
        with patch("gh_only.jirum_manual_queue.enrich_posts",
                   return_value=[deal(94800)]):
            with self.assertRaisesRegex(RuntimeError, "HISTORY_NOT_ADVANCING"):
                collect_since(94743, latest_fetch=lambda: "latest",
                              before_fetch=lambda x: "same", max_pages=3)

    def test_oversized_fifo_does_not_advance_cursor(self):
        with self.assertRaisesRegex(RuntimeError, "OVER_LIMIT"):
            ingest(baseline(), [deal(i) for i in range(94744, 95046)])



class NewDaangnSourceIdentityTests(unittest.TestCase):
    def test_non_coupang_source_skips_first_attempt_and_drains_next(self):
        from gh_only.default_deal_automation import UnresolvedSourceIdentity
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(initial)
        calls = []
        def build(current):
            sid = current["pending"][0]["id"]
            calls.append(sid)
            if sid == 94744:
                raise UnresolvedSourceIdentity(sid, {
                    "status": "DEAL1_UNEXPECTED_DESTINATION", "terminal_non_coupang": True})
            return {"source_id": sid}
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "identity-skip",
                                     "JIRUM_REQUIRE_FRESH_POST": "false",
                                     "DAANGN_BUSAN_CAFE_MODE": "false",
                                     "JIRUM_IMAGE_SOURCE": "lowchart"}), \
             patch("gh_only.jirum_manual_queue.build_next", side_effect=build), \
             patch("gh_only.jirum_manual_publisher.publish_one", return_value={
                 "status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                 "post_url": "https://cafe.daangn.com/posts/94745",
                 "submit_attempted": True}) as publish:
            with patch("gh_only.jirum_manual_queue.time.sleep"):
                self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
            publish.assert_called_once()
        self.assertEqual(calls, [94744, 94745])
        self.assertEqual(store.value["skipped_unverifiable"]["94744"]["status"],
                         "SOURCE_NON_COUPANG_DESTINATION")
        self.assertEqual(store.value["skipped_unverifiable"]["94744"]["attempts"], 1)
        self.assertNotIn("94744", store.value["published"])
        self.assertIn("94745", store.value["published"])
        self.assertEqual(store.value["pending"], [])
        self.assertIsNone(store.value["in_flight"])

    def test_busan_mode_non_coupang_never_claims_or_retries(self):
        from gh_only.default_deal_automation import UnresolvedSourceIdentity
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "identity-skip",
                                     "JIRUM_REQUIRE_FRESH_POST": "false",
                                     "DAANGN_BUSAN_CAFE_MODE": "true",
                                     "JIRUM_IMAGE_SOURCE": "lowchart"}):
            initial, _, _ = ingest(baseline(), [deal(94744)])
            store = FakeStore(initial)
            with patch("gh_only.jirum_manual_queue.build_next", side_effect=UnresolvedSourceIdentity(
                    94744, {"status": "DEAL1_UNEXPECTED_DESTINATION", "terminal_non_coupang": True})) as build, \
                 patch("gh_only.jirum_manual_publisher.publish_one") as publish:
                self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
                build.assert_called_once()
                publish.assert_not_called()
            self.assertEqual(store.value["skipped_unverifiable"]["94744"]["status"],
                             "SOURCE_NON_COUPANG_DESTINATION")
            self.assertEqual(store.value["skipped_unverifiable"]["94744"]["attempts"], 1)
            self.assertEqual(store.value["pending"], [])
            self.assertIsNone(store.value["in_flight"])

    def test_unresolved_source_retries_then_drains_next_item(self):
        from gh_only.default_deal_automation import UnresolvedSourceIdentity
        initial, _, _ = ingest(baseline(), [deal(94744), deal(94745)])
        store = FakeStore(initial)
        def build(current):
            sid = current["pending"][0]["id"]
            if sid == 94744:
                raise UnresolvedSourceIdentity(sid)
            return {"source_id": sid}
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "identity-skip",
                                     "JIRUM_REQUIRE_FRESH_POST": "false",
                                     "DAANGN_BUSAN_CAFE_MODE": "false",
                                     "JIRUM_IMAGE_SOURCE": "lowchart"}), \
             patch("gh_only.jirum_manual_queue.build_next", side_effect=build), \
             patch("gh_only.jirum_manual_publisher.publish_one", return_value={
                 "status": "POST_PUBLISHED_AND_FORMAT_VERIFIED",
                 "post_url": "https://cafe.daangn.com/posts/94745",
                 "submit_attempted": True}) as publish:
            with patch("gh_only.jirum_manual_queue.time.sleep"):
                self.assertEqual(publish_pending(store, drain=True, clock=lambda: 0), 0)
            publish.assert_called_once()
        self.assertEqual(store.value["skipped_unverifiable"]["94744"]["status"],
                         "SOURCE_EXACT_ITEM_UNRESOLVED")
        self.assertIn("94745", store.value["published"])
        self.assertEqual(store.value["pending"], [])
        self.assertIsNone(store.value["in_flight"])


if __name__ == "__main__":
    unittest.main()
