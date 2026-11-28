from datetime import date
from html import escape
import json
from pathlib import Path
import tempfile
import unittest

from bs4 import BeautifulSoup

import extract
from subevents import parse_portuguese_date, parse_pricing_phase, parse_pricing_clock


def race_page(*, schedule="📅 29 Nov • ⏰ Partida: 10:00", prices=None, event_date="2026-11-29"):
    pricing = ""
    if prices is not None:
        pricing = "<div>" + "".join(f"<div>{escape(p)}</div>" for p in prices) + "</div>"
    schedule_html = f"<span>{escape(schedule)}</span>" if schedule is not None else ""
    schema = {"@type": "SportsEvent", "startDate": event_date}
    return f"""<script type="application/ld+json">{json.dumps(schema)}</script>
        <div class="evo_event_content"><div>
            <strong>🏃 Programa de Provas &amp; Sub-eventos</strong>
            <div><div><div>
                <span>Corrida</span><strong>Race</strong>{schedule_html}
            </div>{pricing}</div></div>
        </div></div>"""


class SubeventTests(unittest.TestCase):
    def test_descobrimentos_has_four_subevents_and_all_price_phases(self):
        fixture = Path(__file__).parent / "fixtures/meia-maratona-descobrimentos-subevents.html"
        data = extract.extract_event(fixture.read_text(encoding="utf-8"))
        races = data["subevents"]
        self.assertEqual([race["name"] for race in races], [
            "Meia Maratona (21 km)", "Corrida (10 km)", "Caminhada (4 km)", "Kids Race (500 m)",
        ])
        self.assertEqual([race["time"] for race in races], ["10:00", "09:15", "10:30", "08:45"])
        self.assertTrue(all(race["date"] == "2026-11-29" for race in races))
        self.assertEqual([len(race["pricing"]) for race in races], [7, 6, 6, 4])
        self.assertEqual(races[0]["pricing"], [
            {"name": "1ª Fase", "price": "22,00 €", "until": "2026-06-08"},
            {"name": "2ª Fase", "price": "25,00 €", "until": "2026-09-07"},
            {"name": "3ª Fase", "price": "28,00 €", "until": "2026-10-04"},
            {"name": "4ª Fase", "price": "32,00 €", "until": "2026-11-02"},
            {"name": "5ª Fase", "price": "40,00 €", "until": "2026-11-20"},
            {"name": "Última Hora", "price": "55,00 €", "after": "2026-11-20"},
            {"name": "Inscrição VIP", "price": "110,00 €", "until": "2026-11-02"},
        ])
        for race in races:
            for phase in race["pricing"]:
                self.assertEqual(len({"until", "after"} & phase.keys()), 1)

    def test_missing_optional_subevent_fields_are_not_invented(self):
        data = extract.extract_event(race_page(schedule=None))
        self.assertEqual(data["subevents"], [{"name": "Race", "date": None, "time": None, "pricing": []}])

    def test_dates_support_numeric_iso_and_portuguese_names(self):
        for value in ("29/11/2026", "29/11", "2026-11-29", "29 Nov", "29 de Novembro de 2026"):
            with self.subTest(value=value):
                self.assertEqual(parse_portuguese_date(value, date(2026, 11, 29)), "2026-11-29")
        self.assertEqual(parse_portuguese_date("6 de Março de 2027", None), "2027-03-06")

    def test_yearless_deadlines_use_the_most_recent_occurrence_before_the_race(self):
        phase = parse_pricing_phase("Fase: 10,00 € (até 31/12)", date(2027, 1, 10))
        self.assertEqual(phase["until"], "2026-12-31")
        phase = parse_pricing_phase("Fase: 10,00 € (até 31/12/2025)", date(2027, 1, 10))
        self.assertEqual(phase["until"], "2025-12-31")

    def test_yearless_dates_require_context_and_invalid_dates_raise(self):
        for value, reference in (("29 Nov", None), ("31/02/2026", None), ("29 Foo 2026", None)):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_portuguese_date(value, reference)

    def test_prices_keep_source_text_without_currency_or_numeric_conversion(self):
        for value in (
            "22,00 €", "22.50 EUR", "1.100,25 €", "0 €", "10,00 USD", "10,001 €",
            "£10", "Gratuito", "1 bem alimentar", "Valor a anunciar",
            "10.00 € + 1 bem alimentar", "10 € (kit: t-shirt + seguro)",
        ):
            with self.subTest(value=value):
                phase = parse_pricing_phase(f"Fase: {value} (até 20/11/2026)", None)
                self.assertEqual(phase, {"name": "Fase", "price": value, "until": "2026-11-20"})
                self.assertNotIn("currency", phase)

    def test_unnamed_price_notes_are_not_mistaken_for_a_phase_label(self):
        phase = parse_pricing_phase("10 € (inclui: seguro) (até 20/11/2026)", None)
        self.assertEqual(phase, {
            "name": None, "price": "10 € (inclui: seguro)", "until": "2026-11-20",
        })

    def test_coronado_donation_prices_and_labelled_cutoff_are_preserved(self):
        html = race_page(
            schedule="📅 25 de Outubro de 2026 • ⏰ Partida: 10:00",
            event_date="2026-10-25",
            prices=[
                "Até 18 de Outubro: 10.00 € + 1 bem alimentar (18/10/2026)",
                "Última Hora: 12.50 € + 1 bem alimentar (Após 18/10/2026)",
            ],
        )
        self.assertEqual(extract.extract_event(html)["subevents"][0]["pricing"], [
            {"name": "Até 18 de Outubro", "price": "10.00 € + 1 bem alimentar", "until": "2026-10-18"},
            {"name": "Última Hora", "price": "12.50 € + 1 bem alimentar", "after": "2026-10-18"},
        ])
        phase = parse_pricing_phase("Após 18 de Outubro: Gratuito (18/10/2026)", None)
        self.assertEqual(phase, {"name": "Após 18 de Outubro", "price": "Gratuito", "after": "2026-10-18"})

    def test_conflicting_cutoff_labels_and_dates_raise(self):
        for row in (
            "Até 18 de Outubro: 10 € (17/10/2026)",
            "Até 18 de Outubro: 10 € (após 18/10/2026)",
            "Até 18/10/2025: 10 € (18/10/2026)",
            "Após 01/10/2026: 10 € (01/10/2026 a 18/10/2026)",
        ):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "Conflicting pricing"):
                parse_pricing_phase(row, None)

    def test_sporting_fixture_preserves_all_races_and_qualified_prices(self):
        fixture = Path(__file__).parent / "fixtures/corrida-sporting-subevents.html"
        races = extract.extract_event(fixture.read_text(encoding="utf-8"))["subevents"]
        self.assertEqual([r["name"] for r in races], [
            "Corrida Sporting 10K (Lotação Esgotada) (10 km)",
            "Caminhada Família Leonina 4K (Lotação Esgotada) (4 km)",
            "Corrida Jubas — Crianças (Lotação Esgotada) (300m a 1000m)",
        ])
        self.assertEqual([r["date"] for r in races], ["2026-11-15", "2026-11-15", "2026-11-14"])
        self.assertEqual([r["time"] for r in races], ["10:15", "09:15", "16:00"])
        names = [
            "Até 30 de Setembro — Kit 1 (Sócios / Não Sócios)",
            "1 a 15 de Outubro — Kit 1 (Sócios / Não Sócios)",
            "16 de Outubro a 1 de Novembro — Kit 1 (Sócios / Não Sócios)",
            "2 a 14 de Novembro — Kit 1 (Sócios / Não Sócios — Esgotado)",
        ]
        prices = [
            ["17.00 € / 19.00 € (30/09/2026)", "19.00 € / 21.00 € (15/10/2026)",
             "21.00 € / 23.00 € (01/11/2026)", "23.00 € / 25.00 € (14/11/2026)"],
            ["13.00 € / 15.00 € (30/09/2026)", "15.00 € / 17.00 € (15/10/2026)",
             "17.00 € / 19.00 € (01/11/2026)", "19.00 € / 21.00 € (14/11/2026)"],
        ]
        for race, amounts in zip(races[:2], prices):
            self.assertEqual(race["pricing"], [
                {"name": name, "price": price, "until": None, "after": None}
                for name, price in zip(names, amounts)
            ])
        self.assertEqual(races[2]["pricing"], [{
            "name": "Inscrição Única — Bambis, Benjamins A/B e Infantis (Esgotado)",
            "price": "8.00 € (14/11/2026)", "until": None, "after": None,
        }])

    def test_qualified_calendar_labels_keep_all_text_with_null_boundaries(self):
        for name, price, reference in (
            ("Até 30 de Setembro — Kit 1 (Sócios / Não Sócios)", "17 € (30/09/2026)", None),
            ("Após 30 de Setembro — Kit 1", "19 € (após 30/09/2026)", None),
            ("1 a 15 de Outubro — Kit 1", "19 € (15/10/2026)", None),
            ("15/12 a 15/01 — Kit 1", "19 € (15/01/2027)", None),
            ("Até 30/09/2026 — Kit 1", "17 €", None),
            ("Até 30/09/2026 — Kit 1", "17 € (inclui seguro)", None),
            ("1 a 15/10/2026 — Kit 1", "19 €", None),
            ("1 a 15/10/2026 — Kit 1", "19 € (inclui seguro)", None),
            ("Até 30 de Setembro — Kit 1 às 23:59", "17 € (30/09/2026)", None),
            ("Até 30 de Setembro (às 23:59) — Kit 1", "17 € (30/09/2026)", None),
            ("Até 30 de Setembro — Kit 1 às 23h", "17 € (30/09/2026)", None),
        ):
            with self.subTest(name=name, price=price):
                self.assertEqual(parse_pricing_phase(f"{name}: {price}", reference), {
                    "name": name, "price": price, "until": None, "after": None,
                })

    def test_plain_range_labels_keep_structured_inclusive_boundaries(self):
        for price in ("19 €", "19 € (15/10/2026)", "19 € (até 15/10/2026)"):
            with self.subTest(price=price):
                self.assertEqual(parse_pricing_phase("1 a 15 de Outubro: " + price, date(2026, 11, 15)), {
                    "name": "1 a 15 de Outubro", "price": "19 €",
                    "after": "2026-10-01", "until": "2026-10-15", "after_inclusive": True,
                })
        phase = parse_pricing_phase("1 a 15 de Outubro: 19 € (01/10 a 15/10/2026)", None)
        self.assertEqual(phase["after"], "2026-10-01")
        self.assertEqual(phase["until"], "2026-10-15")

    def test_qualified_calendar_labels_still_reject_conflicting_conditions(self):
        for row in (
            "Até 30 de Setembro — Kit 1: 17 € (29/09/2026)",
            "Até 30 de Setembro — Kit 1: 17 € (após 30/09/2026)",
            "Até 30/09/2025 — Kit 1: 17 € (30/09/2026)",
            "Após 30 de Setembro — Kit 1: 17 € (30/09/2026 a 01/10/2026)",
            "1 a 15 de Outubro — Kit 1: 19 € (14/10/2026)",
            "1 a 15 de Outubro — Kit 1: 19 € (02/10/2026 a 15/10/2026)",
            "1 a 15 de Outubro — Kit 1: 19 € (após 01/10/2026)",
        ):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "Conflicting pricing"):
                parse_pricing_phase(row, None)

    def test_qualified_labels_do_not_hide_invalid_dates_times_or_missing_context(self):
        for label in (
            "Até 31/02/2026 — Kit 1", "Até 30 de Foo de 2026 — Kit 1",
            "16 a 15/10/2026 — Kit 1", "31/11/2026 a 01/12/2026 — Kit 1",
            "Até 30 de Setembro — Kit 1 às 25:00",
            "Até 30 de Setembro (às 25:00) — Kit 1",
            "Até 30 de Setembro — Kit 1 às 23:70",
            "Até 30 de Setembro — Kit 1 às 123:00",
            "Até 30 de Setembro — Kit 1 às 23:599",
            "Até 30 de Setembro — Kit 1 às 25h",
        ):
            for price in ("17 €", "17 € (inclui seguro)", "17 € (30/09/2026)"):
                with self.subTest(label=label, price=price), self.assertRaises(ValueError):
                    parse_pricing_phase(f"{label}: {price}", date(2026, 11, 15))
        with self.assertRaisesRegex(ValueError, "no year"):
            parse_pricing_phase("Até 30 de Setembro — Kit 1: 17 €", None)
        with self.assertRaisesRegex(ValueError, "Empty pricing"):
            parse_pricing_phase("Até 30 de Setembro — Kit 1: (30/09/2026)", None)

    def test_non_calendar_range_labels_and_price_colons_are_not_dates_or_clocks(self):
        for name in ("1 a 15 atletas", "Atletas dos 10 a 15 anos", "Fase 1"):
            self.assertEqual(parse_pricing_phase(f"{name}:10 €", None), {
                "name": name, "price": "10 €", "until": None, "after": None,
            })

    def test_empty_price_still_raises_but_absent_labels_are_null(self):
        self.assertEqual(parse_pricing_phase(": 16 €", None), {"name": None, "price": "16 €", "until": None, "after": None})
        for row in ("Fase: (até 20/11/2026)", "Fase:", "(até 20/11/2026)"):
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "Empty pricing"):
                parse_pricing_phase(row, None)

    def test_pipe_separated_prices_are_all_extracted(self):
        html = race_page(prices=["17€ (até 01/09) | 20€ (até 01/10) | 22€ (até 22/11)"])
        phases = extract.extract_event(html)["subevents"][0]["pricing"]
        self.assertEqual([p["price"] for p in phases], ["17€", "20€", "22€"])
        self.assertTrue(all(p["name"] is None for p in phases))

    def test_pipes_inside_notes_do_not_split_pricing_phases(self):
        html = race_page(prices=["Fase (s/ kit | c/ kit): 10 € (vagas 09:00 | 10:00) | Gratuito"])
        phases = extract.extract_event(html)["subevents"][0]["pricing"]
        self.assertEqual(len(phases), 2)
        self.assertEqual(phases[0]["name"], "Fase (s/ kit | c/ kit)")
        self.assertEqual(phases[0]["price"], "10 € (vagas 09:00 | 10:00)")
        self.assertIsNone(phases[0]["until"])

    def test_pricing_ranges_keep_both_dates_and_include_the_start_day(self):
        cases = (
            ("01/11 a 31/12/2026", date(2027, 5, 22), "2026-11-01", "2026-12-31"),
            ("06 a 08/11/2026", None, "2026-11-06", "2026-11-08"),
            ("de 21/09 a 18/10", date(2026, 10, 25), "2026-09-21", "2026-10-18"),
            ("01/11/2026 a 31/12/2026", None, "2026-11-01", "2026-12-31"),
            ("01/10 a 31/10", date(2026, 11, 29), "2026-10-01", "2026-10-31"),
            ("15/12 a 15/01/2027", None, "2026-12-15", "2027-01-15"),
            ("15/12/2026 a 15/01", None, "2026-12-15", "2027-01-15"),
            ("15/12 a 15/01", date(2027, 2, 1), "2026-12-15", "2027-01-15"),
            ("01/11/2026 a 31/12", date(2028, 5, 1), "2026-11-01", "2026-12-31"),
            ("01/11 a 01/11/2026", None, "2026-11-01", "2026-11-01"),
            ("1 de Novembro a 31 de Dezembro de 2026", None, "2026-11-01", "2026-12-31"),
            ("2026-11-01 a 2026-12-31", None, "2026-11-01", "2026-12-31"),
            ("29/02 a 01/03/2024", None, "2024-02-29", "2024-03-01"),
            ("01/12/2023 a 29/02", None, "2023-12-01", "2024-02-29"),
        )
        for condition, reference, start, end in cases:
            with self.subTest(condition=condition):
                phase = parse_pricing_phase(f"1ª Fase: 25,00 € ({condition})", reference)
                self.assertEqual(phase, {
                    "name": "1ª Fase", "price": "25,00 €",
                    "after": start, "until": end, "after_inclusive": True,
                })

    def test_range_pricing_is_extracted_from_a_subevent_card(self):
        html = race_page(
            schedule="📅 22 de Maio de 2027 • ⏰ Partida: 09:00",
            prices=["1ª Fase: 25,00 € (01/11 a 31/12/2026)"],
            event_date="2027-05-22",
        )
        phase = extract.extract_event(html)["subevents"][0]["pricing"][0]
        self.assertEqual(phase["after"], "2026-11-01")
        self.assertEqual(phase["until"], "2026-12-31")
        self.assertIs(phase["after_inclusive"], True)

    def test_literal_after_cutoffs_remain_exclusive(self):
        phase = parse_pricing_phase("Última Hora: 55,00 € (após 20/11)", date(2026, 11, 29))
        self.assertEqual(phase["after"], "2026-11-20")
        self.assertNotIn("after_inclusive", phase)
        self.assertNotIn("until", phase)

    def test_invalid_unknown_or_reversed_ranges_fail_hard(self):
        for condition in (
            "01/11/2026 a 31/12/2025",
            "31/11 a 31/12/2026",
            "01/11/2026 a 32/12/2026",
            "29/02 a 01/03/2025",
            "01/11 a",
            "a 31/12/2026",
            "01/11 a 10/11 a 31/12/2026",
        ):
            with self.subTest(condition=condition), self.assertRaises(ValueError):
                parse_pricing_phase(f"Fase: 10,00 € ({condition})", date(2027, 5, 22))
        with self.assertRaisesRegex(ValueError, "no year"):
            parse_pricing_phase("Fase: 10,00 € (01/11 a 31/12)", None)

    def test_non_calendar_conditions_keep_all_text_with_unknown_dates(self):
        for value in (
            "10,00 € (vagas limitadas)", "Grátis", "10,00 €", "10,00 € (31/10)",
            "10 € (até 2 dias antes)", "10 € (até 500 inscritos)", "10 € (até 20 alunos)",
            "10 € (até 31/10 às 23:59)", "10 € (até 01/12 (s/ t-shirt))",
            "10 € (01/11 a 31/12/2026 às 23:59)", "10 € (01/11 a 31/12/2026 até limite de vagas)",
            "0,00 € (Apresentação direta na partida (pedido de novo chip até 2 dias antes))",
        ):
            with self.subTest(value=value):
                phase = parse_pricing_phase("Fase: " + value, date(2026, 11, 29))
                self.assertEqual(phase, {"name": "Fase", "price": value, "until": None, "after": None})
        phase = parse_pricing_phase("Atletas Filiados AARAM (com Dorsal/Chip da Época): 0,00 € (Apresentação direta na partida (pedido de novo chip até 2 dias antes))", None)
        self.assertEqual(phase["name"], "Atletas Filiados AARAM (com Dorsal/Chip da Época)")
        self.assertIsNone(phase["until"])
        self.assertIn("pedido de novo chip", phase["price"])

    def test_malformed_calendar_dates_and_parentheses_still_raise(self):
        for value in (
            "Fase: 10,00 € (até 31/10 às 25:00)", "Fase: 10,00 € (até 31/02/2026)",
            "Fase: 10 € (até 31/02/2026 (s/ t-shirt))", "Fase: 10 € (01/11/2026 a 31/12/2025 às 23:59)",
            "Fase: 10 € (até 20 Foo 2026)", "Fase: 10 € (note", "Fase: 10 € note)",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                extract.extract_event(race_page(prices=[value]))

    def test_bad_phase_does_not_disappear_from_a_partially_valid_schedule(self):
        html = race_page(prices=["Fase 1: 22,00 € (até 08/06)", "Fase 2: 10 € (até 31/02/2026)"])
        with self.assertRaisesRegex(ValueError, "subevents.*Race"):
            extract.extract_event(html)

    def test_pricing_clocks_remain_strict(self):
        self.assertEqual(parse_pricing_clock("9h05"), "09:05")
        self.assertEqual(parse_pricing_clock("00:00"), "00:00")
        for value in ("24:00", "10:70", "09:00–12:00", "a definir"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_pricing_clock(value)

    def test_start_times_are_source_text_not_parsed_clocks(self):
        for label in ("Partida", "Partidas"):
            for value in (
                "09:00", "9h05", "09:00 (08:30 Final ITRA NL)", "Várias baterias",
                "Séries 09:00–19:00", "14:20 às 17:00", "a definir",
                "10:00 e 10:15", "9h05, 10:00 e 10:15", "10:00 e 10:00",
                "24:00", "10:70",
            ):
                with self.subTest(label=label, value=value):
                    race = extract.extract_event(race_page(schedule=f"⏰ {label}: {value}"))["subevents"][0]
                    self.assertEqual(race["time"], value)
                    self.assertNotIn("times", race)

    def test_multiple_starts_and_entry_limit_preserve_source_text(self):
        schedule = "📅 31 Jan 2027 • ⏰ Partidas: 10:00 e 10:15 • Limite: 3.000 vagas"
        race = extract.extract_event(race_page(schedule=schedule, event_date="2027-01-31"))["subevents"][0]
        self.assertEqual(race["date"], "2027-01-31")
        self.assertEqual(race["time"], "10:00 e 10:15")
        self.assertEqual(race["schedule_notes"], ["Limite: 3.000 vagas"])
        self.assertNotIn("times", race)

    def test_empty_or_duplicate_time_labels_still_raise(self):
        for schedule in (
            "⏰ Partida:", "⏰ Partidas:",
            "⏰ Partidas: 10:00 e 10:15 • ⏰ Partida: 10:00",
            "⏰ Partida: 10:00 • ⏰ Partida: 11:00",
        ):
            with self.subTest(schedule=schedule), self.assertRaises(ValueError):
                extract.extract_event(race_page(schedule=schedule))

    def test_axtrail_2026_course_limits_and_circuit_are_notes_not_starts(self):
        fixture = Path(__file__).parent / "fixtures/axtrail-2026-subevents.html"
        races = extract.extract_event(fixture.read_text(encoding="utf-8"))["subevents"]
        expected = [
            ("UTAX 107 km", "2026-10-16", "22:00", ["Ultra Trail / 28h limite"]),
            ("TSL 56 km (Final Europeia ITRA NL)", "2026-10-17", "09:00", ["Ultra Trail / 17h limite"]),
            ("TX 33 km (Trail do Xisto)", "2026-10-18", "09:00", ["Trail Longo / 8h limite"]),
            ("MTX 16 km (Mini Trail do Xisto)", "2026-10-18", "10:00", ["Trail Curto / 4h limite"]),
            ("Caminho do Xisto", "2026-10-18", "10:05", None),
            ("AXtrail Kids & Inclusão", "2026-10-18", "10:00", ["Circuito Jovem"]),
        ]
        self.assertEqual([(r["name"], r["date"], r["time"], r.get("schedule_notes")) for r in races], expected)
        self.assertNotIn("schedule_notes", races[4])

    def test_aves_audience_and_circuit_labels_are_notes_not_eligibility_rules(self):
        for start, note in (("10:45", "Familiar e Inclusivo"), ("09:00", "Circuito Jovem por Escalões")):
            with self.subTest(note=note):
                html = race_page(schedule=f"📅 11 Out • ⏰ Partida: {start} • {note}", event_date="2026-10-11")
                self.assertEqual(extract.extract_event(html)["subevents"], [{
                    "name": "Race", "date": "2026-10-11", "time": start,
                    "pricing": [], "schedule_notes": [note],
                }])

    def test_faro_course_note_is_local_to_the_ten_kilometre_card(self):
        fixture = Path(__file__).parent / "fixtures/corrida-cidade-de-faro-subevents.html"
        event = extract.extract_event(fixture.read_text(encoding="utf-8"))
        main, youth = event["subevents"]
        self.assertEqual((main["name"], main["time"]), ("Corrida Cidade de Faro", "10:10"))
        self.assertEqual(main["schedule_notes"], ["Percurso Urbano em Asfalto"])
        self.assertEqual((youth["name"], youth["time"]), ("Escalões de Formação", "09:45"))
        self.assertNotIn("schedule_notes", youth)
        self.assertIsNone(event["surface_type"])

    def test_course_notes_preserve_order_without_inventing_a_start(self):
        notes = ["Circuito Jovem", "Trail Curto / 4h limite"]
        race = extract.extract_event(race_page(schedule=" • ".join(notes)))["subevents"][0]
        self.assertEqual(race["schedule_notes"], notes)
        self.assertIsNone(race["time"])

    def test_bullets_separate_fields_and_ordered_notes_not_a_single_notes_tail(self):
        route = "Percurso de estrada na Ponta do Pargo (ER 222 até ao Amparo e regresso pela Rua Dr. Vasco Augusto França)"
        notes = [route, "Plano (Circuito 3,4 km)", "⏱️ Limite: 2h"]
        schedule = f"{route} • 📅 19 Set • {notes[1]} • ⏰ Partida: 17:30 • {notes[2]}"
        event = extract.extract_event(race_page(schedule=schedule, event_date="2026-09-19"))
        self.assertEqual(event["subevents"], [{
            "name": "Race", "date": "2026-09-19", "time": "17:30",
            "pricing": [], "schedule_notes": notes,
        }])
        self.assertIsNone(event["surface_type"])

    def test_noncalendar_course_and_workout_details_do_not_need_an_exact_wording_match(self):
        for note in (
            "⛰️ Circuito de Formação Juvenil", "Partida na Ponte Vasco da Gama",
            "Trilhos e Montados Alentejanos", "Moderado", "5 Voltas x 1500m + Ergómetros",
            "Corrida 8 km + BTT 11 km + Kayak 3.5 km", "⛰️ 64m a 92m D+",
            "2000m D+ (2087m D+ GPX)", "⛰️ 644m D+ | 1200m D+", "< 1000m D+",
        ):
            with self.subTest(note=note):
                race = extract.extract_event(race_page(schedule="📅 19 Set • " + note))["subevents"][0]
                self.assertIsNone(race["time"])
                self.assertEqual(race["schedule_notes"], [note])

    def test_notes_cannot_hide_broken_structured_fields_or_empty_components(self):
        for tail in (
            "📅 31 Fev", "📅", "⏰ Partida:", "⏰ Partda: 09:00", "Partida: 09:00",
            "🎒 Material Obrigatório:", "Fase 1: 10 €", "09:30", "4 Out",
            "Limite: muitas vagas", "Ultra Trail / 0h limite", "⏰ Partidas: 08:00 • ⏰ Partida: 09:00",
            "Percurso (sem fecho", "Novo campo: X", "•", "",
        ):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                extract.extract_event(race_page(schedule="📅 19 Set • Percurso plano • " + tail))
        html = race_page(schedule="📅 19 Set • Percurso plano").replace(
            "<span>📅 19 Set • Percurso plano</span>", "<h3>📅 19 Set • Percurso plano</h3>",
        )
        with self.assertRaisesRegex(ValueError, "Unknown schedule element"):
            extract.extract_event(html)

    def test_malformed_or_unknown_standalone_course_notes_still_fail(self):
        for note in (
            "Ultra Trail / 0h limite", "Ultra Trail / -2h limite", "Ultra Trail / 2.5h limite",
            "Ultra Trail / 28h", "Ultra Trail / 28h limite extra", "Trail Novo / 8h limite",
            "Circuito Jovem extra", "Circuito Jovem por Escalões extra", "Familiar e Inclusivo extra",
            "Percurso desconhecido", "Percurso Urbano em Asfalto e Terra",
        ):
            with self.subTest(note=note), self.assertRaisesRegex(ValueError, "Unknown schedule component"):
                extract.extract_event(race_page(schedule=note))
        with self.assertRaisesRegex(ValueError, "Duplicate course limit note"):
            extract.extract_event(race_page(schedule="Ultra Trail / 28h limite • Ultra Trail / 17h limite"))

    def test_known_course_annotations_do_not_become_start_times(self):
        schedule = "📅 29 Nov • ⏰ Partida: 10:00 • ⛰️ 1100m D+ • ⛰️ Dificuldade Média/Alta • 🎒 Material Obrigatório: Copo e apito (Controlo Zero às 08:30)"
        race = extract.extract_event(race_page(schedule=schedule))["subevents"][0]
        self.assertEqual(race["date"], "2026-11-29")
        self.assertEqual(race["time"], "10:00")

    def test_elevation_with_d_plus_before_metres_is_not_a_start_time(self):
        race = extract.extract_event(race_page(schedule="📅 29 Nov • ⏰ Partida: 10:00 • ⛰️ D+1050 m"))["subevents"][0]
        self.assertEqual(race["time"], "10:00")
        self.assertEqual(race["date"], "2026-11-29")

    def test_two_elevation_values_do_not_change_schedule_or_pricing(self):
        schedule = "📅 22 de Maio de 2027 • ⏰ Partida: 10:00"
        prices = ["1ª Fase: 5,00 € (01/11 a 31/12/2026)"]
        expected = extract.extract_event(race_page(
            schedule=schedule, prices=prices, event_date="2027-05-22",
        ))["subevents"]
        for elevation in (
            "87m / 145m D+", "⛰️ 87m / 145m D+", "87m/145m D+",
            "87 m / 145 m D+", "87,5m / 145.5m D+ / volta",
            "⛰️ +1649m D+ / Grau 3", "⛰️ +400m D+ / Grau 2 ATRP",
        ):
            with self.subTest(elevation=elevation):
                data = extract.extract_event(race_page(
                    schedule=f"{schedule} • {elevation}",
                    prices=prices, event_date="2027-05-22",
                ))
                self.assertEqual(data["subevents"], [{**expected[0], "schedule_notes": [elevation]}])

    def test_estrela_xtreme_qualified_slot_prices(self):
        ref = date(2027, 9, 11)
        label = "1º Slot (equipas 1 a 3)"
        for price in (
            "150,00 € (75,00 € X2 / 50,00 € X3 por atleta) (Abertura a 27/11/2026 (21:00))",
            "255,00 € (A partir de 25/12/2026 ou esgotar 1º Slot)",
            "295,00 € (Até 29/08/2027 (23:59))",
        ):
            self.assertEqual(parse_pricing_phase(f"{label}: {price}", ref),
                             {"name": label, "price": price, "until": None, "after": None})
        for note in ("Abertura a 31/11/2026 (21:00)", "Abertura a 27/11/2026 (21:60)",
                     "A partir de 35/12/2026 ou esgotar 1º Slot", "Até 29/08/2027 (25:00)"):
            with self.subTest(note=note), self.assertRaises(ValueError):
                parse_pricing_phase(f"{label}: 150,00 € ({note})", ref)

    def test_estrela_xtreme_space_grouped_elevation_is_kept_verbatim(self):
        note = "⛰️ 6 300 m D+"
        race = extract.extract_event(race_page(schedule=note))["subevents"][0]
        self.assertEqual(race["schedule_notes"], [note])
        self.assertIsNone(race["date"])
        self.assertIsNone(race["time"])

    def test_approximate_elevations_remain_verbatim_race_notes(self):
        for note in ("⛰️ ~300 m D+", "⛰️ ~456 m D+"):
            with self.subTest(note=note):
                race = extract.extract_event(race_page(schedule=note))["subevents"][0]
                self.assertEqual(race, {"name": "Race", "date": None, "time": None,
                                        "pricing": [], "schedule_notes": [note]})

    def test_elevation_only_does_not_invent_a_date_or_time(self):
        race = extract.extract_event(race_page(schedule="87m / 145m D+"))["subevents"][0]
        self.assertIsNone(race["date"])
        self.assertIsNone(race["time"])
        self.assertEqual(race["pricing"], [])

    def test_malformed_or_unknown_elevation_formats_still_raise(self):
        for elevation in (
            "87m / unknown D+", "87m / 145 D+", "87m / 145km D+",
            "87m / 145m / 200m D+", "-87m / 145m D+", "87€ / 145€ D+",
            "87m / 145m D+ extra text", "⛰️ 6 30 m D+", "⛰️ 6300 000 m D+",
            "⛰️ ~300 km D+", "⛰️ ~~300 m D+", "⛰️ ~ m D+", "⛰️ ~300 m D+ extra",
        ):
            with self.subTest(elevation=elevation):
                with self.assertRaisesRegex(ValueError, "Unknown schedule component"):
                    extract.extract_event(race_page(schedule=f"📅 29 Nov • {elevation}"))

    def test_explicit_race_date_pairs_and_ranges_preserve_all_days(self):
        for value, parent, start, end in (
            ("26 a 29 Nov", "2026-11-26", "2026-11-26", "2026-11-29"),
            ("11 e 13 Dez", "2026-12-11", "2026-12-11", "2026-12-13"),
            ("31 Dez a 1 Jan", "2026-12-31", "2026-12-31", "2027-01-01"),
        ):
            with self.subTest(value=value):
                race = extract.extract_event(race_page(schedule="📅 " + value, event_date=parent))["subevents"][0]
                self.assertEqual(race["date"], start)
                self.assertEqual(race["date_end"], end)
                if " e " in value:
                    self.assertEqual(race["dates"], [start, end])
                else:
                    self.assertNotIn("dates", race)

    def test_unknown_or_duplicate_schedule_components_raise(self):
        for schedule in ("unknown", "📅 28, 29 e 30 Nov", "📅 29 Nov • 📅 30 Nov", "⏰ Partida:"):
            with self.subTest(schedule=schedule), self.assertRaises(ValueError):
                extract.extract_event(race_page(schedule=schedule))

    def test_empty_or_unknown_layouts_raise(self):
        html = race_page(prices=[])
        with self.assertRaisesRegex(ValueError, "pricing"):
            extract.extract_event(html)
        html = race_page().replace("<strong>Race</strong>", "<b>Race</b>")
        with self.assertRaisesRegex(ValueError, "name"):
            extract.extract_event(html)
        html = race_page().replace("Programa de Provas &amp; Sub-eventos", "Programa de Provas Novo")
        with self.assertRaisesRegex(ValueError, "heading"):
            extract.extract_event(html)

    def test_extra_program_grids_and_loose_heading_text_are_errors(self):
        for extra_grid in (True, False):
            with self.subTest(extra_grid=extra_grid):
                soup = BeautifulSoup(race_page(), "html.parser")
                if extra_grid:
                    heading = soup.find("strong", string=lambda value: value and "Programa" in value)
                    heading.parent.append(soup.new_tag("div"))
                else:
                    name = soup.find("strong", string="Race")
                    name.parent.append("Unknown schedule format")
                with self.assertRaisesRegex(ValueError, "Unexpected extra|Unparsed text"):
                    extract.extract_event(str(soup))

    def test_explicit_offers_without_supported_cards_are_not_silently_ignored(self):
        schema = {"@type": "SportsEvent", "offers": [{"@type": "Offer", "price": "20"}]}
        html = f'<script type="application/ld+json">{json.dumps(schema)}</script>'
        with self.assertRaisesRegex(ValueError, "no supported HTML race program"):
            extract.extract_event(html)

    def test_failed_extraction_preserves_previous_json(self):
        with tempfile.TemporaryDirectory() as directory:
            page = Path(directory) / "page.html"
            output = page.with_name("data.json")
            output.write_text('{"previous": true}\n')
            page.write_text(race_page(prices=["10 € (até 31/02/2026)"]))
            with self.assertRaises(ValueError):
                extract.extract_file(page)
            self.assertEqual(output.read_text(), '{"previous": true}\n')
            self.assertFalse(page.with_name("data.json.tmp").exists())

    def test_unparsed_text_outside_price_rows_is_an_error(self):
        html = race_page(prices=["Fase: 10,00 € (até 20/11)"])
        soup = BeautifulSoup(html, "html.parser")
        row = soup.find(string=lambda value: value and "Fase:" in value).parent
        row.parent.append("Extra condition not represented by a phase")
        with self.assertRaisesRegex(ValueError, "Unparsed text"):
            extract.extract_event(str(soup))


class StrictFieldTests(unittest.TestCase):
    def schema_html(self, **fields):
        schema = {"@type": "SportsEvent", **fields}
        return f'<script type="application/ld+json">{json.dumps(schema)}</script><div class="evo_event_content"></div>'

    def test_malformed_jsonld_raises_even_when_another_script_is_valid(self):
        html = '<script type="application/ld+json">{broken}</script>' + self.schema_html(name="Race")
        with self.assertRaisesRegex(ValueError, "Invalid JSON-LD script #1"):
            extract.extract_event(html)

    def test_invalid_schema_shapes_raise(self):
        for value in (42, None, {"@type": 42}, {"@graph": "wrong"}):
            html = f'<script type="application/ld+json">{json.dumps(value)}</script><div class="evo_event_content"></div>'
            with self.subTest(value=value), self.assertRaises(ValueError):
                extract.extract_event(html)

    def test_unknown_category_and_circuit_slugs_raise(self):
        for taxonomy in ("event_type-brand-new", "event_type_5-brand-new"):
            with self.subTest(taxonomy=taxonomy), self.assertRaisesRegex(ValueError, "Unknown.*slugs"):
                extract.extract_event(f'<div class="evo_event_content {taxonomy}"></div>')

    def test_malformed_present_fields_raise_instead_of_using_fallbacks(self):
        for fields in (
            {"name": 42}, {"name": ""}, {"description": []}, {"image": {}},
            {"organizer": []}, {"organizer": {}}, {"location": []}, {"location": {}},
            {"offers": 0}, {"subEvent": "unknown"},
            {"location": {"name": "Town", "address": 42}},
            {"startDate": "2026-11-29Tnot-a-time"},
            {"startDate": "2026-11-29", "endDate": "2026-11-28"},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                extract.extract_event(self.schema_html(**fields))

    def test_invalid_html_identifiers_dates_urls_and_metadata_raise(self):
        for html in (
            '<div class="evo_event_content" id="unexpected"></div>',
            '<div class="evo_event_content" data-event_id="not-numeric"></div>',
            '<div class="evo_event_content"><span class="evcal_cblock" data-smon="novembro"></span></div>',
            '<link rel="canonical" href="javascript:bad()"><div class="evo_event_content"></div>',
            '<meta property="article:modified_time" content="yesterday"><div class="evo_event_content"></div>',
        ):
            with self.subTest(html=html), self.assertRaises(ValueError):
                extract.extract_event(html)

    def test_conflicting_metadata_is_an_error(self):
        html = '''<meta name="description" content="First"><meta name="description" content="Second">
            <div class="evo_event_content"></div>'''
        with self.assertRaisesRegex(ValueError, "Conflicting meta"):
            extract.extract_event(html)


if __name__ == "__main__":
    unittest.main()
