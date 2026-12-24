"""Offline regression for Daangn's duplicate '글쓰기' buttons.

No network calls and no click happens in these tests.
"""
import unittest
from datetime import datetime, timedelta, timezone

from gh_only.jirum_manual_publisher import (
    choose_editor_submit_index, fit_title_to_limit, leading_image_ui_prefix,
    deal_expired_before_submit, target_for_cafe, restored_live_gate,
    restored_board_label, format_daangn_publish_title,
)


class OwnerGlobalPauseTests(unittest.TestCase):
    def test_live_publish_is_blocked_before_browser_and_before_receipts(self):
        from unittest.mock import patch
        from gh_only.jirum_manual_publisher import publish_one
        for target in ("https://cafe.daangn.com/hal-injeongbo-h",
                       "https://cafe.daangn.com/f97o44",
                       "https://cafe.daangn.com/busan-sageonsag",
                       "https://cafe.daangn.com/i-gagyeog-mos-c"):
            with self.subTest(target=target), patch.dict(
                    "os.environ", {"DAANGN_CAFE_TARGET_URL": target,
                                   "DAANGN_CAFE_PUBLISH_ENABLED": "true",
                                   "DAANGN_PUBLISH_PAUSED": "false"}):
                result = publish_one({"source_id": 104580})
                self.assertEqual(result["error_reason"], "DAANGN_GLOBAL_PUBLISH_PAUSED")
                self.assertEqual(result["status"], "ABORTED_BEFORE_SUBMIT")
                self.assertIs(result["submit_attempted"], False)
                self.assertIsNone(result["post_url"])


class SubmitConfirmationTests(unittest.TestCase):
    prefix = "/hal-injeongbo-h/posts/"
    editor = "https://cafe.daangn.com" + prefix + "new"
    post = "https://cafe.daangn.com" + prefix + "verified-Abcd1234?from=write"

    def test_wait_recovers_slow_navigation_without_reclick(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import SubmitObservation, wait_for_post_after_submit
        page = Mock(url=self.editor)
        page.locator.return_value.evaluate_all.return_value = []
        ticks = []
        def advance(_):
            ticks.append(1)
            if len(ticks) == 20:  # 10s, later than the old 7.5s timeout.
                page.url = self.post
        page.wait_for_timeout.side_effect = advance
        ob = SubmitObservation()
        self.assertEqual(wait_for_post_after_submit(page, self.prefix, ob), self.post)
        self.assertEqual(len(ticks), 20)
        page.goto.assert_not_called()
        page.click.assert_not_called()

    def test_no_navigation_is_uncertain_not_success_and_never_resubmits(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import SubmitObservation, wait_for_post_after_submit
        page = Mock(url=self.editor)
        page.locator.return_value.evaluate_all.return_value = []
        ob = SubmitObservation()
        self.assertIsNone(wait_for_post_after_submit(page, self.prefix, ob, wait_seconds=2))
        self.assertEqual(ob.evidence()["reason"], "DAANGN_SUBMIT_OUTCOME_UNCERTAIN")
        self.assertEqual(ob.evidence()["landing"], "EDITOR")
        page.goto.assert_not_called()
        page.click.assert_not_called()

    def test_wrong_cafe_feed_and_editor_are_not_post_receipts(self):
        from gh_only.jirum_manual_publisher import published_post_url
        for url in (self.editor, "https://cafe.daangn.com" + self.prefix,
                    self.post.replace("hal-injeongbo-h", "another"),
                    self.post.replace("cafe.daangn.com", "evil.example"),
                    self.post.replace("verified-Abcd1234", "verified/edit")):
            self.assertIsNone(published_post_url(url, self.prefix))
        self.assertEqual(published_post_url(self.post, self.prefix), self.post)

    def test_site_messages_and_http_status_are_safe_and_distinct(self):
        from gh_only.jirum_manual_publisher import classify_submit_message, SubmitObservation
        self.assertEqual(classify_submit_message("오늘 게시글 작성 한도를 초과했습니다. 개인정보"), "DAANGN_SUBMIT_DAILY_LIMIT")
        self.assertEqual(classify_submit_message("너무 많은 요청입니다."), "DAANGN_SUBMIT_RATE_LIMITED")
        self.assertEqual(classify_submit_message("글쓰기 권한이 없습니다"), "DAANGN_SUBMIT_ACCESS_RESTRICTED")
        self.assertIsNone(classify_submit_message("상품 정보와 가격"))
        ob = SubmitObservation()
        ob.http_statuses.add(429)
        self.assertEqual(ob.reason(), "DAANGN_SUBMIT_HTTP_429")
        ob.api_reasons.add("DAANGN_SUBMIT_DAILY_LIMIT")
        self.assertEqual(ob.reason(), "DAANGN_SUBMIT_DAILY_LIMIT")
        self.assertNotIn("개인정보", str(ob.evidence()))

    def test_submission_dialog_is_recorded_and_never_auto_confirmed(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import SubmitObservation
        page = Mock()
        page.locator.return_value.evaluate_all.return_value = []
        observation = SubmitObservation()
        observation.attach(page, self.prefix)
        handlers = {name: handler for (name, handler), _ in page.on.call_args_list}
        dialog = Mock(type="confirm", message="계속 진행하시겠어요?")
        handlers["dialog"](dialog)
        dialog.dismiss.assert_called_once()
        dialog.accept.assert_not_called()
        self.assertEqual(observation.reason(), "DAANGN_SUBMIT_CONFIRMATION_REQUIRED")

    def test_first_party_write_response_exposes_only_status_and_error_category(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import SubmitObservation
        page = Mock()
        page.locator.return_value.evaluate_all.return_value = []
        observation = SubmitObservation()
        observation.attach(page, self.prefix)
        handlers = {name: handler for (name, handler), _ in page.on.call_args_list}
        req = Mock(url="https://cafe.daangn.com/api", method="POST", resource_type="fetch")
        response = Mock(status=200, request=req, url=req.url,
                        headers={"content-type": "application/json"})
        response.json.return_value = {"errors": [{"message": "게시글 작성이 제한되었습니다. private"}]}
        req.response.return_value = response
        handlers["response"](response)
        handlers["requestfinished"](req)
        self.assertEqual(observation.reason(), "DAANGN_SUBMIT_ACCESS_RESTRICTED")
        self.assertEqual(observation.evidence()["http_statuses"], [200])
        self.assertNotIn("private", str(observation.evidence()))

    def test_server_action_200_envelope_classifies_frequency_without_raw_text(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import SubmitObservation
        page = Mock()
        page.locator.return_value.evaluate_all.return_value = []
        observation = SubmitObservation()
        observation.attach(page, self.prefix)
        handlers = {name: handler for (name, handler), _ in page.on.call_args_list}
        req = Mock(url="https://cafe.daangn.com/submit", method="POST", resource_type="fetch")
        response = Mock(status=200, request=req, url=req.url,
                        headers={"content-type": "text/x-component"})
        response.text.return_value = '0:{"success":false,"message":"너무 자주 글을 등록하고 있어요. private"}'
        req.response.return_value = response
        handlers["response"](response)
        handlers["requestfinished"](req)
        evidence = observation.evidence()
        self.assertEqual(evidence["response_formats"], ["SERVER_ACTION"])
        self.assertEqual(evidence["reason"], "DAANGN_SUBMIT_RATE_LIMITED")
        self.assertIn("FREQUENCY", evidence["api_markers"])
        self.assertNotIn("private", str(evidence))

    def test_generic_toast_keeps_only_allowlisted_markers(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import SubmitObservation
        page = Mock(url=self.editor)
        page.locator.return_value.evaluate_all.return_value = ["이미지 업로드 처리중 secret123"]
        observation = SubmitObservation()
        observation.sample(page, self.prefix)
        self.assertTrue(observation.observed_alerts)
        self.assertIn("IMAGE", observation.evidence()["ui_markers"])
        self.assertIn("WAIT", observation.evidence()["ui_markers"])
        self.assertNotIn("secret123", str(observation.evidence()))

    def test_format_rechecks_only_reads_after_delayed_hydration(self):
        from unittest.mock import Mock, patch
        from gh_only.jirum_manual_publisher import wait_for_published_format
        page = Mock(url=self.post)
        with patch("gh_only.jirum_manual_publisher.read_published_format",
                   side_effect=[{"photo_visible": False}, {"photo_visible": True}]) as read:
            self.assertEqual(wait_for_published_format(page, {}, "title", "board", "target", None),
                             {"photo_visible": True})
        self.assertEqual(read.call_count, 2)
        page.wait_for_timeout.assert_called_once()
        page.click.assert_not_called()


class RestoredCafeTests(unittest.TestCase):
    def test_editor_navigation_classifies_cafe_redirect_without_retry(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import open_editor_before_submit
        for slug in ("hal-injeongbo-h", "f97o44"):
            prefix = "/" + slug + "/posts/"
            page = Mock(url="https://cafe.daangn.com/" + slug)
            page.goto.return_value.status = 200
            result = {}
            with self.assertRaisesRegex(RuntimeError, "REDIRECTED_TO_CAFE"):
                open_editor_before_submit(page, "https://cafe.daangn.com" + prefix + "new",
                                          prefix, result, timeout_error=TimeoutError)
            page.goto.assert_called_once()
            self.assertEqual(result["http_status"], 200)
            self.assertEqual(result["editor_navigation_attempts"], 1)

    def test_editor_navigation_does_not_retry_auth_denial_or_rate_limit(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import open_editor_before_submit
        prefix = "/f97o44/posts/"
        target = "https://cafe.daangn.com" + prefix + "new"
        for status, reason in ((401, "AUTH_REQUIRED"), (403, "ACCESS_DENIED"),
                               (429, "RATE_LIMITED"), (404, "HTTP_UNEXPECTED")):
            page = Mock(url=target)
            page.goto.return_value.status = status
            with self.assertRaisesRegex(RuntimeError, reason):
                open_editor_before_submit(page, target, prefix, {}, timeout_error=TimeoutError)
            page.goto.assert_called_once()

    def test_editor_navigation_retries_only_one_transient_failure(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import open_editor_before_submit
        prefix = "/f97o44/posts/"
        target = "https://cafe.daangn.com" + prefix + "new"
        for first in (Mock(status=503), TimeoutError("timeout"), None):
            page = Mock(url=target)
            page.goto.side_effect = [first, Mock(status=200)]
            result = {}
            open_editor_before_submit(page, target, prefix, result, timeout_error=TimeoutError)
            self.assertEqual(page.goto.call_count, 2)
            self.assertEqual(result["http_status"], 200)
            self.assertIsNone(result["editor_navigation_reason"])
        page = Mock(url=target)
        page.goto.return_value.status = 503
        with self.assertRaisesRegex(RuntimeError, "TEMPORARY_UNAVAILABLE"):
            open_editor_before_submit(page, target, prefix, {}, timeout_error=TimeoutError)
        self.assertEqual(page.goto.call_count, 2)

    def test_editor_login_redirect_does_not_log_private_path(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import open_editor_before_submit
        page = Mock(url="https://accounts.daangn.com/login?token=private")
        page.goto.return_value.status = 200
        result = {}
        with self.assertRaisesRegex(RuntimeError, "AUTH_REQUIRED"):
            open_editor_before_submit(page, "https://cafe.daangn.com/f97o44/posts/new",
                                      "/f97o44/posts/", result, timeout_error=TimeoutError)
        self.assertIsNone(result["page_path"])
        self.assertNotIn("private", str(result))

    def test_new_cafe_editor_target(self):
        self.assertEqual(
            target_for_cafe("https://cafe.daangn.com/hal-injeongbo-h"),
            ("https://cafe.daangn.com/hal-injeongbo-h/posts/new",
             "/hal-injeongbo-h/posts/")
        )
        for target in (
            "https://evil.example/hal-injeongbo-h",
            "http://cafe.daangn.com/hal-injeongbo-h",
            "https://cafe.daangn.com/hal-injeongbo-h/posts/new",
            "https://cafe.daangn.com/hal-injeongbo-h?redirect=evil",
            "https://cafe.daangn.com/another-cafe",
            "https://cafe.daangn.com/kupang-teuggaye",
        ):
            with self.subTest(target=target):
                with self.assertRaisesRegex(RuntimeError, "TARGET_NOT_APPROVED"):
                    target_for_cafe(target)

    def test_restored_board_requires_exact_live_label(self):
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {
            "DAANGN_CAFE_RESTORED":"true",
            "DAANGN_CAFE_BOARD_LABEL":"🔥 할인정보",
        }):
            self.assertEqual(restored_board_label(), "🔥 할인정보")
        for retired in ("🔥 오늘의핫딜", "🔥 핫딜정보", "💰 할인혜택"):
            with self.subTest(retired=retired), patch.dict(os.environ, {
                "DAANGN_CAFE_RESTORED":"true",
                "DAANGN_CAFE_BOARD_LABEL":retired,
            }):
                with self.assertRaisesRegex(RuntimeError,"BOARD_LABEL_UNVERIFIED"):
                    restored_board_label()

    def test_restored_board_waits_for_exact_option_before_selection(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import wait_for_restored_board
        page = Mock()
        wait_for_restored_board(page)
        page.wait_for_function.assert_called_once()
        self.assertEqual(page.wait_for_function.call_args.kwargs,
                         {"arg": "🔥 할인정보", "timeout": 15000})
        self.assertIn("boards[0].options", page.wait_for_function.call_args.args[0])

    def test_restored_board_verifies_breadcrumb_id_not_sidebar_or_cafe_name(self):
        from unittest.mock import Mock
        from gh_only.jirum_manual_publisher import restored_published_board_verified
        page = Mock()
        link = page.locator.return_value
        link.count.return_value = 1
        link.get_attribute.return_value = "/hal-injeongbo-h/boards/🔥-할인정보-4P53JNbj"
        self.assertTrue(restored_published_board_verified(page))
        page.locator.assert_called_with('[aria-label="Breadcrumb"] a[href*="/hal-injeongbo-h/boards/"]')
        for wrong in ("/hal-injeongbo-h/boards/💰-할인혜택-9AObqxyj",
                      "/hal-injeongbo-h/boards/🔥-할인정보-yj81JlzA",
                      "https://evil.example/hal-injeongbo-h/boards/🔥-할인정보-4P53JNbj",
                      "/other/boards/🔥-할인정보-4P53JNbj", None):
            with self.subTest(wrong=wrong):
                link.get_attribute.return_value = wrong
                self.assertFalse(restored_published_board_verified(page))
        link.get_attribute.return_value = "/hal-injeongbo-h/boards/🔥-할인정보-4P53JNbj"
        for count in (0, 2):
            link.count.return_value = count
            self.assertFalse(restored_published_board_verified(page))

    def test_legacy_board_label_verification_unchanged(self):
        from gh_only.jirum_manual_publisher import board_label_visible
        self.assertTrue(board_label_visible("오늘의 핫딜", "🔥 오늘의 핫딜"))
        self.assertFalse(board_label_visible("💰 할인혜택", "🔥 오늘의 핫딜"))

    def test_publish_guard_requires_every_condition(self):
        import os
        from unittest.mock import patch
        base = {
            "DAANGN_CAFE_RESTORED":"true",
            "DAANGN_CAFE_PUBLISH_ENABLED":"true",
            "DAANGN_CAFE_PARTNERS_PERMISSION_CONFIRMED":"true",
            "DAANGN_PUBLISH_PAUSED":"false",
            "DAANGN_OFFICIAL_API_LINK_ENABLED":"true",
            "COUPANG_PARTNER_SUBID":"",
            "DAANGN_CAFE_TARGET_URL":"https://cafe.daangn.com/hal-injeongbo-h",
            "DAANGN_CAFE_BOARD_LABEL":"🔥 할인정보",
        }
        with patch.dict(os.environ, base):
            self.assertTrue(restored_live_gate())
        for missing in base:
            with self.subTest(missing=missing):
                blocked = ("true" if missing == "DAANGN_PUBLISH_PAUSED"
                       else "cafe" if missing == "COUPANG_PARTNER_SUBID"
                       else "false")
                with patch.dict(os.environ, {**base, missing: blocked}):
                    self.assertFalse(restored_live_gate())


class SubmitAgeReplayTests(unittest.TestCase):
    def test_five_explicit_user_replays_only(self):
        now = datetime(2026, 11, 4, 3, 0, tzinfo=timezone.utc)
        stamp = (now - timedelta(hours=2)).isoformat()
        for mid in range(94986, 94991):
            self.assertFalse(deal_expired_before_submit({
                "source_id": mid, "posted_at_utc": stamp,
                "manual_replay_approved": True}, reference=now))
            self.assertTrue(deal_expired_before_submit({
                "source_id": mid, "posted_at_utc": stamp}, reference=now))
        self.assertTrue(deal_expired_before_submit({
            "source_id": 94991, "posted_at_utc": stamp,
            "manual_replay_approved": True}, reference=now))
        self.assertFalse(deal_expired_before_submit({
            "source_id": 94991,
            "posted_at_utc": (now-timedelta(minutes=20)).isoformat()},
            reference=now))
        self.assertTrue(deal_expired_before_submit({
            "source_id": 94986, "posted_at_utc": "invalid",
            "manual_replay_approved": True}, reference=now))


class SubmitAnchorTests(unittest.TestCase):
    def test_header_write_button_is_never_selected(self):
        buttons = [
            {"index": 0, "visible": True, "below_editor": False, "enabled": True},
            {"index": 1, "visible": True, "below_editor": True, "enabled": False},
        ]
        self.assertEqual(choose_editor_submit_index(buttons), 1)

    def test_two_below_editor_are_ambiguous(self):
        buttons = [
            {"index": 0, "visible": True, "below_editor": True},
            {"index": 1, "visible": True, "below_editor": True},
        ]
        self.assertIsNone(choose_editor_submit_index(buttons))

    def test_hidden_and_top_buttons_are_not_selected(self):
        buttons = [
            {"index": 0, "visible": True, "below_editor": False},
            {"index": 1, "visible": False, "below_editor": True},
        ]
        self.assertIsNone(choose_editor_submit_index(buttons))

    def test_one_valid_editor_submit(self):
        buttons = [{"index": 3, "visible": True, "below_editor": True}]
        self.assertEqual(choose_editor_submit_index(buttons), 3)


class DaangnPublishTitleTests(unittest.TestCase):
    def test_replaces_only_legacy_title_prefix(self):
        title = "[쿠팡🔥핫딜] 쿠팡 상품명 [25%할인]"
        self.assertEqual(
            format_daangn_publish_title(title),
            "[🔥핫딜] 쿠팡 상품명 [25%할인]",
        )

    def test_new_prefix_is_idempotent(self):
        title = "[🔥핫딜] 샐러드 컵 [15%할인]"
        self.assertEqual(format_daangn_publish_title(title), title)

    def test_missing_prefix_is_added(self):
        self.assertEqual(format_daangn_publish_title("상품명"), "[🔥핫딜] 상품명")

    def test_mirror_keeps_original_title(self):
        title = "[쿠팡🔥핫딜] 기존 제목 [15%할인]"
        self.assertEqual(format_daangn_publish_title(title, mirror=True), title)

    def test_new_prefix_and_discount_survive_editor_limit(self):
        title = "[쿠팡🔥핫딜] " + "상품명 " * 25 + "[25%할인]"
        fitted = fit_title_to_limit(format_daangn_publish_title(title), 50)
        self.assertLessEqual(len(fitted), 50)
        self.assertTrue(fitted.startswith("[🔥핫딜] "))
        self.assertTrue(fitted.endswith("[25%할인]"))


class DaangnTitleLengthTests(unittest.TestCase):
    def test_long_title_retains_discount_suffix_with_fifty_char_limit(self):
        title = "[쿠팡🔥핫딜] 바닐라코 클린 잇 제로 포어 클래리파잉 클렌징 밤, 180ml, 1개 [25%할인]"
        self.assertGreater(len(title), 50)
        fitted = fit_title_to_limit(title, 50)
        self.assertLessEqual(len(fitted), 50)
        self.assertTrue(fitted.startswith("[쿠팡🔥핫딜] 바닐라코"))
        self.assertTrue(fitted.endswith("[25%할인]"))

    def test_short_title_stays_unchanged(self):
        title = "[쿠팡🔥핫딜] 샐러드 컵 [15%할인]"
        self.assertEqual(fit_title_to_limit(title, 50), title)

    def test_without_discount_truncates_safely(self):
        title = "[쿠팡🔥핫딜] " + "상품" * 35
        self.assertLessEqual(len(fit_title_to_limit(title, 45)), 45)

    def test_implausible_title_length_rejected(self):
        with self.assertRaises(ValueError):
            fit_title_to_limit("긴 제목", 4)


class EditorPhotoPrefixTests(unittest.TestCase):
    def test_short_image_ui_prefix_before_exact_body(self):
        body = "상품명 테스트\n🛒 쿠팡에서 상품정보 더보기 : https://link.coupang.com/re/AFFSDP?key=1\n이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다."
        observed = "이미지 업로드 상태표시와 관리메뉴\n" + body
        self.assertEqual(
            leading_image_ui_prefix(observed, body),
            "이미지업로드상태표시와관리메뉴",
        )

    def test_changed_body_is_rejected(self):
        body = "상품 링크 https://link.coupang.com/re/AFFSDP?key=1"
        self.assertIsNone(leading_image_ui_prefix("사진 " + body.replace("key=1", "key=2"), body))

    def test_extra_text_after_footer_is_rejected(self):
        body = "상품 링크 https://link.coupang.com/re/AFFSDP?key=1"
        self.assertIsNone(leading_image_ui_prefix("이미지 " + body + " 추가 문구", body))

    def test_excessive_prefix_is_rejected(self):
        body = "본문 그대로"
        self.assertIsNone(leading_image_ui_prefix("허용안됨" * 40 + body, body))

    def test_normalized_whitespace_is_accepted(self):
        self.assertEqual(leading_image_ui_prefix("A  B\n C", "A B C"), "")


if __name__ == "__main__":
    unittest.main()
