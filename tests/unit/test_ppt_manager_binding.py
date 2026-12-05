"""Deterministic native deck binding tests; no COM or Office processes."""
import os
import unittest
from contextlib import contextmanager
from types import SimpleNamespace as NS
from unittest.mock import Mock

from app.managers.ppt_manager import PPTManager, canonical_deck_id


class Collection:
    def __init__(self, *items):
        self.items = items
        self.Count = len(items)

    def __call__(self, index):
        return self.items[index - 1]


def deck(name, full_name=None, hwnd=None):
    view = NS(Slide=NS(SlideIndex=2), Next=Mock(), Previous=Mock(),
              GotoSlide=Mock(), GotoClick=Mock(), GetClickIndex=Mock(return_value=1),
              GetClickCount=Mock(return_value=5))
    view.GotoClick.side_effect = lambda click: setattr(view.GetClickIndex, "return_value", click)
    pres = NS(Name=name, FullName=full_name or name, Slides=NS(Count=10),
              Windows=Collection(NS(View=view)))
    window = NS(Presentation=pres, View=view, HWND=hwnd or 0)
    return pres, window


class BindingTests(unittest.TestCase):
    def manager(self, presentations, windows, **kwargs):
        manager = PPTManager(**kwargs)
        app = NS(Presentations=Collection(*presentations),
                 SlideShowWindows=Collection(*windows),
                 ActivePresentation=presentations[-1] if presentations else None)

        @contextmanager
        def session(**kwargs):
            yield app
        manager._ppt_com = session
        return manager

    def setUp(self):
        self.a, self.aw = deck('A.pptx', 'C:/decks/A.pptx', 101)
        self.b, self.bw = deck('B.pptx', 'C:/decks/B.pptx', 202)
        self.m = self.manager([self.a, self.b], [self.bw, self.aw])

    def test_edit_mode_rejects_animation_and_router_records_failed(self):
        from app.control import ControlAuthority, ActionStatus
        from app.managers.presentation_router import PresentationRouter
        m = self.manager([self.a], [])
        self.assertEqual(m.goto_state(3, 2), (False, 'slideshow_not_running'))
        self.aw.View.GotoSlide.assert_not_called()
        router = PresentationRouter(m, None, ControlAuthority(armed=True))
        router.select('native')
        self.assertEqual(router.execute('goto', 3, 2), (False, 'slideshow_not_running'))
        self.assertEqual(router._last_receipt.status, ActionStatus.FAILED)
        self.assertTrue(m.goto_state(3, 0)[0])
        self.aw.View.GotoSlide.assert_called_once_with(3)

    def test_same_slide_step_zero_reset_and_refusal(self):
        self.m.bind_deck(canonical_deck_id(self.a)[0])
        view = self.aw.View
        view.Slide.SlideIndex = 3
        view.GetClickIndex.return_value = 2
        self.assertTrue(self.m.goto_state(3, 0)[0])
        view.GotoClick.assert_called_once_with(0)
        self.assertEqual(view.GetClickIndex(), 0)
        view.GetClickIndex.return_value = 2
        view.GotoClick.side_effect = None
        self.assertEqual(self.m.goto_state(3, 0), (False, 'step_reset_failed'))

    def test_step_zero_fallback_and_unreadable_index(self):
        self.m.bind_deck(canonical_deck_id(self.a)[0])
        view = self.aw.View
        view.Slide.SlideIndex = 3
        view.GetClickIndex.return_value = 2
        view.GotoClick.side_effect = RuntimeError('unsupported')
        view.GotoSlide.side_effect = lambda page: setattr(view.GetClickIndex, 'return_value', 0)
        self.assertTrue(self.m.goto_state(3, 0)[0])
        view.GotoSlide.assert_called_with(3)
        view.GetClickIndex.side_effect = RuntimeError('unreadable')
        self.assertEqual(self.m.goto_state(3, 0), (False, 'step_unverified'))
        view.GotoClick.side_effect = None
        self.assertEqual(self.m.goto_state(3, 2), (False, 'step_unverified'))
        view.GotoClick.side_effect = RuntimeError('unsupported')
        view.GotoSlide.side_effect = RuntimeError('refused')
        self.assertEqual(self.m.goto_state(3, 0), (False, 'step_reset_failed'))

    def test_router_records_unverified_step_as_unknown(self):
        from app.control import ControlAuthority, ActionStatus
        from app.managers.presentation_router import PresentationRouter
        authority = ControlAuthority(armed=True)
        self.m.bind_deck(canonical_deck_id(self.a)[0])
        self.aw.View.GetClickIndex.side_effect = RuntimeError('unreadable')
        router = PresentationRouter(self.m, None, authority)
        router.select('native')
        for click in (0, 2):
            self.assertEqual(router.execute('goto', 3, click), (False, 'step_unverified'))
            self.assertEqual(router._last_receipt.status, ActionStatus.UNKNOWN)
            self.assertEqual(router._last_receipt.reason, 'step_unverified')

    def test_out_of_range_never_clamps_or_advances(self):
        self.m.bind_deck(canonical_deck_id(self.a)[0])
        view = self.aw.View
        view.GetClickCount.return_value = 0
        self.assertEqual(self.m.goto_state(3, 2), (False, 'click_out_of_range'))
        view.GotoClick.assert_not_called()
        view.Next.assert_not_called()

    def test_every_success_verifies_step(self):
        self.m.bind_deck(canonical_deck_id(self.a)[0])
        view = self.aw.View
        for click in (0, 2):
            with self.subTest(click=click):
                view.GetClickIndex.reset_mock()
                view.GetClickIndex.return_value = click
                self.assertTrue(self.m.goto_state(3, click)[0])
                view.GetClickIndex.assert_called()
        # A step-zero precheck cannot substitute for the final observation.
        view.GetClickIndex.side_effect = [0, 1]
        self.assertEqual(self.m.goto_state(3, 0), (False, 'step_reset_failed'))

    def test_router_fallback_unreadable_is_unknown(self):
        from app.control import ControlAuthority, ActionStatus
        from app.managers.presentation_router import PresentationRouter
        self.m.bind_deck(canonical_deck_id(self.a)[0])
        self.aw.View.GotoClick.side_effect = RuntimeError('unsupported')
        self.aw.View.GetClickIndex.side_effect = RuntimeError('unreadable')
        router = PresentationRouter(self.m, None, ControlAuthority(armed=True))
        router.select('native')
        self.assertEqual(router.execute('goto', 3, 2), (False, 'step_unverified'))
        self.assertEqual(router._last_receipt.status, ActionStatus.UNKNOWN)
        self.aw.View.Next.assert_not_called()

    def actions(self, m):
        return [lambda: m.jump_to_page(3), m.next_step, m.prev_step,
                lambda: m.goto_state(3, 2), lambda: m.place_slideshow_on_rect(0, 0, 800, 600)]

    def assert_no_mutations(self, *windows):
        for w in windows:
            for name in ('Next', 'Previous', 'GotoSlide', 'GotoClick'):
                getattr(w.View, name).assert_not_called()
            self.assertFalse(hasattr(w, 'Width'))

    def test_unbound_multiple_refuses_every_action(self):
        for action in self.actions(self.m):
            ok, error = action()
            self.assertFalse(ok)
            self.assertIn('ambiguous_open_presentations', error)
        self.assertIn('ambiguous_open_presentations', self.m.get_status()['ambiguity_error'])
        self.assert_no_mutations(self.aw, self.bw)

    def test_binding_ignores_active_deck_and_first_show(self):
        identity = canonical_deck_id(self.a)[0]
        self.assertEqual(self.m.bind_deck(identity), identity)
        status = self.m.get_status()
        self.assertEqual((status['deck_id'], status['slideshow_hwnd']), (identity, 101))
        for action in self.actions(self.m)[:4]:
            self.assertTrue(action()[0])
        self.aw.View.Next.assert_called_once()
        self.aw.View.Previous.assert_called_once()
        self.aw.View.GotoSlide.assert_called_with(3)
        self.aw.View.GotoClick.assert_called_with(2)
        self.assert_no_mutations(self.bw)
        self.assertEqual(len(self.m.list_open_presentations()), 2)

    def test_missing_binding_fails_closed(self):
        self.m.bind_deck('C:/decks/C.pptx')
        self.assertEqual(self.m.get_status()['ambiguity_error'], 'bound_deck_not_open')
        for action in self.actions(self.m):
            self.assertEqual(action(), (False, 'bound_deck_not_open'))
        self.assert_no_mutations(self.aw, self.bw)

    def test_unsaved_requires_canonical_explicit_binding(self):
        pres, window = deck('Presentation1')
        m = self.manager([pres], [window])
        self.assertEqual(canonical_deck_id(pres), ('unsaved:Presentation1', False))
        for action in self.actions(m):
            self.assertIn('unsaved', action()[1])
        m.bind_deck('Presentation1')
        self.assertFalse(m.next_step()[0])
        m.bind_deck('unsaved:Presentation1')
        self.assertTrue(m.jump_to_page(3)[0])

    def test_placement_points_at_each_dpi(self):
        for dpi in (96, 120, 144, 192):
            with self.subTest(dpi=dpi):
                pres, window = deck('A', 'C:/A.pptx')
                m = self.manager([pres], [window])
                self.assertTrue(m.place_slideshow_on_rect(-1200, 80, 1600, 900, dpi=dpi)[0])
                self.assertEqual((window.Left, window.Top, window.Width, window.Height),
                                 tuple(v * 72.0 / dpi for v in (-1200, 80, 1600, 900)))

    def test_hwnd_placement_uses_physical_pixels(self):
        for dpi in (96, 120, 144, 192):
            hook = Mock(return_value=True)
            m = self.manager([self.a, self.b], [self.bw, self.aw], window_placement_hook=hook)
            m.bind_deck(canonical_deck_id(self.a)[0])
            self.assertTrue(m.place_slideshow_on_rect(-1600, 50, 1600, 900, dpi=dpi)[0])
            hook.assert_called_once_with(101, -1600, 50, 1600, 900, True)
            self.assertFalse(hasattr(self.aw, 'Width'))

    def test_validation_and_hwnd_failure_fallback(self):
        hook = Mock(side_effect=OSError('unavailable'))
        m = self.manager([self.a], [self.aw], window_placement_hook=hook)
        for width, height, dpi in ((0, 2, 96), (2, -1, 96), (2, 2, 0)):
            self.assertFalse(m.place_slideshow_on_rect(0, 0, width, height, dpi=dpi)[0])
        hook.assert_not_called()
        self.assertTrue(m.place_slideshow_on_rect(0, 0, 1200, 800, dpi=120)[0])
        self.assertEqual(self.aw.Width, 720)

    def test_no_other_decks_show_or_edit_window(self):
        m = self.manager([self.a, self.b], [self.bw])
        m.bind_deck(canonical_deck_id(self.a)[0])
        self.assertEqual(m.place_slideshow_on_rect(0, 0, 10, 10),
                         (False, 'slideshow_not_running'))
        self.assertTrue(m.next_step()[0])
        self.aw.View.GotoSlide.assert_called_once_with(3)
        self.assert_no_mutations(self.bw)

    def test_unique_name_and_duplicate_name(self):
        self.m.bind_deck('a.PPTX')
        self.assertTrue(self.m.next_step()[0])
        other, window = deck('A.pptx', 'C:/other/A.pptx')
        m = self.manager([self.a, other], [self.aw, window])
        m.bind_deck('A.pptx')
        self.assertEqual(m.next_step(), (False, 'ambiguous_bound_deck'))

    def test_owner_wrappers_match_canonical_path(self):
        proxy, _ = deck('A.pptx', self.a.FullName)
        self.aw.Presentation = proxy
        self.m.bind_deck(canonical_deck_id(self.a)[0])
        self.assertEqual(self.m.get_status()['slideshow_hwnd'], 101)

    def test_unknown_click_is_not_confirmed(self):
        self.m.bind_deck(canonical_deck_id(self.a)[0])
        self.aw.View.GetClickIndex.side_effect = RuntimeError('unsupported')
        self.assertIsNone(self.m.get_status()['click_index'])
        self.aw.View.GotoClick.side_effect = RuntimeError('unsupported')
        self.assertEqual(self.m.goto_state(2, 3), (False, 'step_unverified'))
        self.aw.View.Next.assert_not_called()

    def test_single_saved_legacy_and_empty(self):
        m = self.manager([self.a], [self.aw])
        self.assertTrue(m.jump_to_page(4)[0])
        self.assertEqual(canonical_deck_id(self.a),
                         (os.path.normcase(os.path.abspath(self.a.FullName)), True))
        empty = self.manager([], [])
        self.assertEqual(empty.next_step(), (False, 'no_presentation_open'))


if __name__ == '__main__':
    unittest.main()
