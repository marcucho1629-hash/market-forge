import unittest

from scanner.research.swing_outcomes import outcome
from scanner.swing_intelligence import annotate, price_plan, reviewed_catalyst, structural_targets


class SwingIntelligence(unittest.TestCase):
    def setUp(self):
        self.hourly=[dict(h=101,l=100,c=100.5)]*4+[dict(h=102,l=101,c=101.5)]
        self.daily=[dict(h=h,l=100) for h in (101,107,103,110,104)]
        self.row=dict(eligible=True,chase="LOW",hourly_aligned=True,relative_spy_5d_pct=2,
                      direction="BULLISH",horizon="Overnight")

    def test_observed_targets_and_confidence(self):
        review=annotate(self.row,self.daily,self.hourly)
        self.assertEqual(review["classification"],"HIGH CONFIDENCE")
        plan=review["plan"]
        self.assertEqual((plan["entry_trigger"],plan["invalidation"]),(101,100))
        self.assertEqual((plan["target_1"],plan["target_2"]),(107,110))
        self.assertTrue(plan["target_1_meets_2r"])
        self.assertEqual(annotate(dict(self.row,chase="MED"),self.daily,self.hourly)
                         ["classification"],"WATCH")

    def test_bearish_targets_use_observed_lows_in_directional_order(self):
        def mirror(bar):
            shadow=dict(h=200-bar["l"],l=200-bar["h"])
            if "c" in bar:
                shadow["c"]=200-bar["c"]
            return shadow
        plan=price_plan(list(map(mirror,self.daily)),list(map(mirror,self.hourly)),
                        "BEARISH","Overnight")
        self.assertEqual(plan["structure"],"BREAKDOWN")
        self.assertEqual((plan["entry_trigger"],plan["invalidation"]),(99,100))
        self.assertEqual((plan["target_1"],plan["target_2"]),(93,90))
        self.assertGreater(plan["target_1_move_pct"],0)

    def test_missing_targets_stay_missing_and_blocked_stays_blocked(self):
        plan=price_plan(self.hourly,self.hourly,"BULLISH","Overnight")
        self.assertIsNone(plan["target_1"])
        self.assertIsNone(plan["target_1_meets_2r"])
        blocked=annotate(dict(self.row,eligible=False,reason="choppy_daily"),self.daily,self.hourly)
        self.assertEqual(blocked,dict(classification="BLOCKED",reasons=["choppy_daily"],plan=None))

    def test_structural_targets_use_confirmed_observed_horizon_levels(self):
        daily = [{"h": h, "l": 99} for h in (102, 103, 108, 103, 102, 115)]
        plan = {"risk_reference": 101, "invalidation": 100}
        result = structural_targets(plan, daily, [], "BULLISH", "2-5")
        self.assertEqual(result["targets"], [{"price": 108, "move_pct": 6.931,
                                               "reward_to_risk": 7.0}])
        self.assertEqual(structural_targets(plan, daily, [], "BULLISH", "5-10")
                         ["targets"], [])
        self.assertEqual(structural_targets(plan, daily, [], "BULLISH", "Overnight")
                         ["targets"], [])

    def test_catalyst_requires_matching_reviewed_source_document(self):
        evidence=dict(document_id="doc",source="Bigdata.com",published_at="t",first_seen_at="u",
                      known_at="v",url="https://example.test",direction="LONG",score=90,
                      rationale="specific impact",supporting_excerpt="source passage")
        doc=dict(status="ready_for_review",title="Actual headline",published_at="t",first_seen_at="u",
                 text="body: source passage")
        self.assertEqual(reviewed_catalyst({"quality-news-document:doc":doc},evidence)["headline"],
                         "Actual headline")
        self.assertIsNone(reviewed_catalyst({},evidence))

    def test_forward_outcome_excludes_ambiguous_daily_order(self):
        plan=price_plan(self.daily,self.hourly,"BULLISH","Overnight")
        self.assertEqual(outcome(plan,"BULLISH",[dict(h=108,l=99)],True),
                         ("ambiguous_trigger_bar",False))
        self.assertEqual(outcome(plan,"BULLISH",[dict(h=102,l=100.2),dict(h=108,l=102)],True),
                         ("target_1",True))
        self.assertEqual(outcome(plan,"BULLISH",[dict(h=102,l=100.2)],False),
                         ("right_censored",False))
