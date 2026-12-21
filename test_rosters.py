import json
import unittest

import pymupdf
from pydantic import ValidationError

from models import (
    LCLS,
    PDF_ROOT,
    CategorizedRosterEntry,
    Category,
    Endstation,
    Instrument,
    Roster,
    RosterEntry,
)
from rosters import contact, parse_roster, person, printed_splits

COLUMNS = ["Prop No", "Spokesperson", "Category", "Title", "POC", "Inst"]
ENTRY = {
    "proposal_id": "1019262",
    "activity": None,
    "instrument": "rix",
    "endstation": "chemrixs",
    "spokesperson": {
        "name": "Linda Young",
        "given_name": "Linda",
        "family_name": "Young",
    },
    "title": "Radiolysis",
    "point_of_contact": {
        "name": "Garratt",
        "given_name": None,
        "family_name": "Garratt",
    },
    "category": "Campaign",
}
PLAIN = {k: v for k, v in ENTRY.items() if k not in ("point_of_contact", "category")}


def roster_json(entries: list[dict]) -> Roster:
    return Roster.model_validate_json(
        json.dumps(
            {
                "schema_version": 1,
                "facility": "lcls",
                "cycle": "run27",
                "source": {"schedule": PDF_ROOT + "2026-11/example.pdf"},
                "columns": COLUMNS,
                "entries": entries,
            }
        )
    )


def table_pdf(pages: list[list[list[str]]], ruled: bool) -> bytes:
    with pymupdf.open() as doc:
        doc.new_page()  # The grid page.
        for rows in pages:
            page = doc.new_page(width=800, height=400)
            edges = [20, 120, 260, 360, 580, 680, 780][: len(rows[0]) + 1]
            for i, row in enumerate(rows):
                top = 40 + i * 30
                for left, text in zip(edges, row):
                    page.insert_text((left + 4, top + 20), text, fontsize=9)
                page.draw_line((edges[0], top), (edges[-1], top))
            bottom = 40 + len(rows) * 30
            page.draw_line((edges[0], bottom), (edges[-1], bottom))
            if ruled:
                for x in edges:
                    page.draw_line((x, 40), (x, bottom))
        return doc.tobytes()


class RosterTests(unittest.TestCase):
    def test_names_split_into_given_and_family(self):
        def check(name, given, family):
            parsed = person(name)
            self.assertEqual(parsed.name, name)
            self.assertEqual((parsed.given_name, parsed.family_name), (given, family))

        check("ALBERT, FELICIE", "FELICIE", "ALBERT")
        check("Linda Young", "Linda", "Young")
        check("J. Nathan Hohman", "J. Nathan", "Hohman")
        check("Tim Brandt van Driel", "Tim Brandt", "van Driel")
        check("Aliaksei (Alex) Halavanau", "Aliaksei", "Halavanau")
        check("Christopher Schofield (SP", "Christopher", "Schofield")
        check("Woodhouse", None, "Woodhouse")
        self.assertIsNone(person(""))

    def test_comma_order_splits_the_same_name_printed_plainly(self):
        splits = printed_splits(
            [person("Valdivia Leiva, Maria Pia"), person("Linda Young")]
        )
        for name in ("Maria Pia Valdivia Leiva", "MARIA PIA VALDIVIA LEIVA (SP)"):
            parsed = person(name, splits)
            self.assertEqual(parsed.name, name)
            self.assertEqual(
                (parsed.given_name.casefold(), parsed.family_name.casefold()),
                ("maria pia", "valdivia leiva"),
            )
        self.assertEqual(
            person("Tim Brandt van Driel", splits).given_name, "Tim Brandt"
        )

    def test_comma_order_split_ignores_hyphens(self):
        splits = printed_splits([person("Alonso-Mori, Roberto")])
        for name, family in [
            ("roberto alonso mori", "alonso mori"),
            ("Roberto Alonso-Mori (Sp)", "Alonso-Mori"),
        ]:
            self.assertEqual(person(name, splits).family_name, family)

    def test_contacts_are_family_names(self):
        def check(name, family):
            parsed = contact(name)
            self.assertEqual((parsed.given_name, parsed.family_name), (None, family))

        check("Garratt", "Garratt")
        check("Lee SX", "Lee")
        check("van Driel", "van Driel")
        check("Sosa Alfaro", "Sosa Alfaro")
        for missing in ("", "N/A", "#N/A"):
            self.assertIsNone(contact(missing))
            self.assertIsNone(person(missing))

    def test_ruled_table_continues_across_pages(self):
        header, entries = parse_roster(
            table_pdf(
                [
                    [
                        COLUMNS,
                        [
                            "L-10282",
                            "Linda Young",
                            "Campaign",
                            "Radiolysis",
                            "Garratt",
                            "ChemRIXS",
                        ],
                    ],
                    [["TC-MFX", "Leland Gee", "IH-COMM", "Training", "Lee SX", "MFX"]],
                ],
                ruled=True,
            )
        )
        self.assertEqual(header, COLUMNS)
        first, second = entries
        assert isinstance(first, CategorizedRosterEntry)
        assert isinstance(second, CategorizedRosterEntry)
        self.assertEqual(
            (first.proposal_id, first.activity, first.instrument, first.endstation),
            ("L10282", None, Instrument.RIX, Endstation.CHEMRIXS),
        )
        self.assertEqual((second.instrument, second.endstation), (Instrument.MFX, None))
        self.assertEqual((second.proposal_id, second.activity), (None, "TC-MFX"))
        self.assertEqual(second.point_of_contact, contact("Lee SX"))
        self.assertEqual(second.category, Category.IH_COMM)

    def test_unruled_columns_come_from_word_gaps(self):
        header, entries = parse_roster(
            table_pdf(
                [
                    [
                        ["Proposal #", "Instrument", "Spokesperson", "Title"],
                        ["LP42", "SXR", "Abbamonte, Peter", "Charge modes in cuprates"],
                    ]
                ],
                ruled=False,
            )
        )
        self.assertEqual(header, ["Proposal #", "Instrument", "Spokesperson", "Title"])
        (only,) = entries
        assert isinstance(only, RosterEntry)
        self.assertEqual(only.title, "Charge modes in cuprates")
        self.assertEqual(only.spokesperson, person("Abbamonte, Peter"))

    def test_one_table_version_per_roster(self):
        self.assertIsInstance(roster_json([ENTRY]).entries[0], CategorizedRosterEntry)
        for entries in [
            [ENTRY, PLAIN],
            [ENTRY | {"activity": "COMM"}],
            [ENTRY | {"proposal_id": None}],
            [ENTRY | {"instrument": "RIX"}],
            [ENTRY | {"instrument": "tmo"}],
        ]:
            with self.subTest(entries=entries), self.assertRaises(ValidationError):
                roster_json(entries)
        mixed = [
            CategorizedRosterEntry.model_validate_json(json.dumps(ENTRY)),
            RosterEntry.model_validate_json(json.dumps(PLAIN)),
        ]
        with self.assertRaises(ValidationError):
            Roster.model_validate(
                roster_json([ENTRY]).model_dump() | {"entries": mixed}
            )

    def test_schema_version_true_is_not_one(self):
        raw = roster_json([ENTRY]).model_dump(mode="json") | {"schema_version": True}
        with self.assertRaisesRegex(ValidationError, "schema_version"):
            Roster.model_validate_json(json.dumps(raw))

    def test_committed_rosters(self):
        paths = list((LCLS / "rosters").glob("run*.json"))
        self.assertTrue(paths)
        people = []
        for path in paths:
            with self.subTest(path=path.name):
                roster = Roster.model_validate_json(path.read_bytes())
                self.assertEqual(roster.cycle, path.stem)
                people += [
                    row.spokesperson for row in roster.entries if row.spokesperson
                ]
        splits = printed_splits(people)
        for someone in people:
            with self.subTest(name=someone.name):
                self.assertEqual(person(someone.name, splits), someone)
        names = json.loads((LCLS / "xray/cycles.json").read_text())["cycles"]
        self.assertLessEqual({p.stem for p in paths}, {c["name"] for c in names})


if __name__ == "__main__":
    unittest.main()
