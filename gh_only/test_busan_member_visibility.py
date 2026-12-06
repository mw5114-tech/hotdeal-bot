import unittest
from unittest.mock import Mock
from gh_only.jirum_manual_publisher import select_busan_members_only,verify_busan_members_only

class BusanMemberTests(unittest.TestCase):
    def controls(self, initial=False, count=2, click_works=True):
        page=Mock()
        radios=Mock(); radios.count.return_value=count
        labels=Mock()
        member=Mock(); public=Mock()
        member.count.return_value=public.count.return_value=1
        member.is_visible.return_value=public.is_visible.return_value=True
        m=Mock(); p=Mock()
        m.count.return_value=p.count.return_value=1
        member.locator.return_value=m; public.locator.return_value=p
        state={"member":initial}
        m.is_checked.side_effect=lambda:state["member"]
        p.is_checked.side_effect=lambda:not state["member"]
        member.click.side_effect=lambda **kw:state.update(member=True) if click_works else None
        labels.filter.side_effect=lambda **kw:member if "멤버" in kw["has_text"].pattern else public
        page.locator.side_effect=lambda s:labels if s=="label" else radios
        return page,member,state

    def test_select_and_verify_then_reset_fails(self):
        page,label,state=self.controls()
        self.assertTrue(select_busan_members_only(page))
        label.click.assert_called_once()
        self.assertTrue(verify_busan_members_only(page))
        state["member"]=False
        with self.assertRaisesRegex(RuntimeError,"NO_SUBMIT"):
            verify_busan_members_only(page)

    def test_already_selected_no_click(self):
        page,label,_=self.controls(initial=True)
        self.assertTrue(select_busan_members_only(page))
        label.click.assert_not_called()

    def test_missing_or_ambiguous_radio_blocks(self):
        for count in (0,1,3):
            page,label,_=self.controls(count=count)
            with self.assertRaisesRegex(RuntimeError,"CONTROLS_NOT_VERIFIED"):
                select_busan_members_only(page)
            label.click.assert_not_called()

    def test_selection_not_persisted_blocks(self):
        page,label,_=self.controls(click_works=False)
        with self.assertRaisesRegex(RuntimeError,"NO_SUBMIT"):
            select_busan_members_only(page)
