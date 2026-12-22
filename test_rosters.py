import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf
from pydantic import ValidationError

from models import (
    PDF_ROOT,
    Category,
    Endstation,
    IdentityMatch,
    Instrument,
    People,
    Roster,
)
from rosters import contact, hold_new_people, parse_roster, person, printed_splits
from store import Archive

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
        self.assertEqual(only.title, "Charge modes in cuprates")
        self.assertEqual(only.spokesperson, person("Abbamonte, Peter"))
        self.assertEqual((only.point_of_contact, only.category), (None, None))
        self.assertTrue(
            {"point_of_contact", "category"}.isdisjoint(
                json.loads(only.model_dump_json())
            )
        )

    def test_failed_page_stops_the_parse(self):
        row = ["L-10282", "Linda Young", "Campaign", "Radiolysis", "Garratt", "MFX"]
        pdf = table_pdf([[COLUMNS, row], [row]], ruled=True)
        read_tables = pymupdf.Page.find_tables

        # PyMuPDF returns None when it fails on a page.
        def fail_on_last(page, *args, **kwargs):
            return None if page.number == 2 else read_tables(page, *args, **kwargs)

        with (
            patch.object(pymupdf.Page, "find_tables", fail_on_last),
            self.assertRaisesRegex(ValueError, "page 2 of"),
        ):
            parse_roster(pdf)

    def test_blank_cells_are_null(self):
        blank = ["L-10282", "Linda Young", "", "Radiolysis", "", "ChemRIXS"]
        _, (only,) = parse_roster(table_pdf([[COLUMNS, blank]], ruled=True))
        saved = json.loads(only.model_dump_json())
        self.assertIsNone(saved["point_of_contact"])
        self.assertIsNone(saved["category"])

    def test_entries_share_their_columns(self):
        without_category = {k: v for k, v in ENTRY.items() if k != "category"}
        roster_json([without_category])
        with self.assertRaisesRegex(ValidationError, "same columns"):
            roster_json([ENTRY, without_category])

    def test_invalid_entries(self):
        for entries in [
            [ENTRY | {"activity": "COMM"}],
            [ENTRY | {"proposal_id": None}],
            [ENTRY | {"instrument": "RIX"}],
            [ENTRY | {"instrument": "tmo"}],
        ]:
            with self.subTest(entries=entries), self.assertRaises(ValidationError):
                roster_json(entries)

    def test_schema_version_true_is_not_one(self):
        raw = roster_json([ENTRY]).model_dump(mode="json") | {"schema_version": True}
        with self.assertRaisesRegex(ValidationError, "schema_version"):
            Roster.model_validate_json(json.dumps(raw))

    def test_committed_rosters(self):
        rosters = Archive().rosters.all()
        self.assertTrue(rosters)
        people = [
            row.spokesperson
            for roster in rosters
            for row in roster.entries
            if row.spokesperson
        ]
        splits = printed_splits(people)
        for someone in people:
            with self.subTest(name=someone.name):
                self.assertEqual(person(someone.name, splits), someone)
        # A roster stays when a reviewer deletes its run's file.
        # Run 3's PDF prints no proposal table.
        self.assertLessEqual(
            set(Archive().schedules.cycles()) - {"run3"},
            {roster.cycle for roster in rosters},
        )


ORCID = "0000-0002-1825-0097"


def people(*identities: dict) -> People:
    raw = {"schema_version": 1, "facility": "lcls", "people": list(identities)}
    return People.model_validate_json(json.dumps(raw))


def identity(printed: str, match: str = "confirmed", **ids: str | None) -> dict:
    return {
        "given_name": "Josiah",
        "family_name": "Carberry",
        "match": match,
        "orcid": ORCID if match == "confirmed" else None,
        "google_scholar": None,
        "roster_names": [printed],
    } | ids


class PeopleTests(unittest.TestCase):
    def test_orcids_carry_a_valid_check_digit(self):
        for orcid in (ORCID, "0000-0002-1694-233X"):
            people(identity("Josiah Carberry", orcid=orcid))
        with self.assertRaisesRegex(ValidationError, "check digit"):
            people(identity("Josiah Carberry", orcid="0000-0002-1825-0098"))

    def test_only_confirmed_people_have_ids(self):
        for wrong in (
            identity("Carberry", orcid=None),
            identity("Carberry", "unsure", orcid=ORCID),
            identity("Carberry", "not_found", google_scholar="Ut8gtycAAAAJ"),
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValidationError):
                people(wrong)

    def test_a_roster_name_or_orcid_belongs_to_one_person(self):
        for twice in (
            [identity("Carberry", "unsure"), identity("Carberry", "not_found")],
            [identity("Carberry"), identity("Carberry, Josiah")],
        ):
            with (
                self.subTest(twice=twice),
                self.assertRaisesRegex(ValidationError, "one person"),
            ):
                people(*twice)

    def test_new_names_wait_for_review(self):
        with tempfile.TemporaryDirectory() as name:
            archive = Archive(Path(name))
            known = identity("Carberry, Josiah", "unsure")
            gone = identity("No Longer Printed", "unreviewed")
            archive.people.save(people(known, gone))
            entries = [
                ENTRY | {"point_of_contact": contact(name).model_dump()}
                for name in ("Lee SX", "Lee JH", "Ada Lovelace")
            ] + [
                ENTRY | {"spokesperson": person(name).model_dump()}
                for name in ("Carberry, Josiah", "Lovelace, Ada", "Ada Lovelace")
            ]
            archive.rosters.save(roster_json(entries))
            # A second pass changes nothing.
            for _ in range(2):
                hold_new_people(archive)
                listed = archive.people.read().people
                self.assertEqual(
                    [(p.match, p.roster_names) for p in listed],
                    [
                        (IdentityMatch.UNSURE, ["Carberry, Josiah"]),
                        (IdentityMatch.UNREVIEWED, ["Garratt"]),
                        (IdentityMatch.UNREVIEWED, ["Lee JH"]),
                        (IdentityMatch.UNREVIEWED, ["Lee SX"]),
                        (IdentityMatch.UNREVIEWED, ["Ada Lovelace", "Lovelace, Ada"]),
                        (IdentityMatch.UNREVIEWED, ["Linda Young"]),
                    ],
                )

    def test_everyone_printed_in_rosters_is_listed(self):
        found = Archive().people.read()
        printed = {
            someone.name
            for roster in Archive().rosters.all()
            for row in roster.entries
            for someone in (row.spokesperson, row.point_of_contact)
            if someone
        }
        names = {name for person in found.people for name in person.roster_names}
        self.assertLessEqual(printed, names)


if __name__ == "__main__":
    unittest.main()
