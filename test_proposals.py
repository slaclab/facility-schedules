import unittest

from proposals import glued_proposals, proposal_number, title_proposal


class ProposalTests(unittest.TestCase):
    def test_extract_only_unambiguous_proposals(self):
        for title, expected in [
            ("L-10136 / l10136", "L10136"),
            ("P092", "P092"),
            ("LV30", "LV30"),
            ("MFX 1012510 and 1012511", None),
            ("mfx101251026", None),
            ("Commissioning", None),
        ]:
            with self.subTest(title=title):
                self.assertEqual(title_proposal(title), expected)

    def test_grid_labels_glue_proposals_to_their_neighbors(self):
        for text, expected in [
            ("LW07X392", [(0, "LW07"), (4, "X392")]),
            ("D1019223", [(1, "1019223")]),
            ("L-10136", [(0, "L10136")]),
            ("Fromme", []),
        ]:
            with self.subTest(text=text):
                self.assertEqual(glued_proposals(text), expected)

    def test_a_cell_holds_a_proposal_only_when_it_is_all_there_is(self):
        self.assertEqual(proposal_number("L-10282"), "L10282")
        self.assertEqual(proposal_number("U110"), "U110")
        self.assertIsNone(proposal_number("TC-MFX"))
        self.assertIsNone(proposal_number("LW07X392"))
