import hashlib
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from diagnostics import cloud_research_dispatcher as dispatcher
from scanner.calendar import schedule


class MatchedAgendaTests(unittest.TestCase):
    def test_dec16_plan_matches_approved_file_without_network_or_journal(self):
        output = io.StringIO()
        with patch.object(dispatcher, "Preview") as client, patch.object(dispatcher, "Journal") as journal, redirect_stdout(output):
            self.assertEqual(dispatcher.main(["2026-12-16", "--paired-weakness"]), 0)
        client.assert_not_called()
        journal.assert_not_called()
        # SHA-256 of market-forge-dec16-v41-matched-shadow-plan.json
        self.assertEqual(hashlib.sha256(output.getvalue().encode()).hexdigest(),
                         "a06cbd2f9dc0933057373b6695c4d627bbc6c253a90897a3183f4e8909793e35")

    def test_opt_in_only_adds_24_unique_slots(self):
        session = schedule("2026-12-16")
        base, _ = dispatcher.agenda(session)
        jobs, _ = dispatcher.agenda(session, paired_weakness=True)
        self.assertEqual(len(base), 154)
        self.assertEqual(len(jobs), 178)
        self.assertEqual(len({at for at, _ in jobs}), 178)
        self.assertEqual([j for j in jobs if j[1] != dispatcher.WEAKNESS_SHADOW], base)

    def test_short_session_stops_before_close(self):
        session = {"open": "2026-11-27T14:30:00+00:00", "close": "2026-11-27T18:00:00+00:00"}
        jobs, close = dispatcher.agenda(session, paired_weakness=True)
        self.assertTrue(all(at < close for at, _ in jobs))
        self.assertEqual(sum(path == dispatcher.WEAKNESS_SHADOW for _, path in jobs), 12)
