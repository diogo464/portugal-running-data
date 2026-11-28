import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import extract


SCHEMA = {
    "@type": ["Event", "SportsEvent"],
    "name": "Corta Mato Escolar Tomar 2026",
    "url": "https://www.portugalrunning.com/eventos/corta-mato-escolar-tomar/",
    "startDate": "2026-11-18T00:30:00+01:00",
    "description": "Uma prova para os mais novos.",
    "image": [
        "https://example.com/cover.webp",
        {"@type": "ImageObject", "contentUrl": "https://example.com/poster.webp"},
        "https://example.com/cover.webp",
    ],
    "organizer": {"@type": "Organization", "name": "Câmara Municipal de Tomar"},
    "location": {
        "@type": "Place",
        "name": "Regimento de Infantaria 15",
        "address": {
            "@type": "PostalAddress",
            "streetAddress": "Estrada do Barreiro",
            "addressLocality": "Tomar",
            "addressRegion": "Santarém",
            "addressCountry": {"@type": "Country", "name": "PT"},
        },
    },
}


def make_html(schema=SCHEMA):
    structured_data = json.dumps(schema, ensure_ascii=False)
    return f"""<!doctype html><html><head>
      <link rel="canonical" href="https://www.portugalrunning.com/eventos/corta-mato-escolar-tomar/">
      <meta property="og:title" content="An SEO title, not the event title">
      <meta property="og:image" content="https://example.com/social.webp">
      <meta name="description" content="Metadata summary">
      <meta property="article:modified_time" content="2026-11-18T10:00:00Z">
      <script type="application/ld+json">{structured_data}</script>
    </head><body>
      <div class="related event_type-trail event_type_5-majors"></div>
      <div id="post-74548" class="evo_event_content event_type-corta-mato
          event_type-ocr-kids event_type-hyrox
          event_type_5-circuito-4-estacoes
          event_organizer-tomar">
        <span class="evcal_event_title">Fallback title</span>
        <div class="eventon_desc_in">
          <style>.bad {{ display: none; }}</style>
          <p>Uma <strong>corrida</strong> &amp; caminhada.</p>
          <script>malicious();</script><noscript>fallback advertisement</noscript>
          <svg><text>decorative icon</text></svg>
        </div>
        <div id="event_extra2">
          <a href="https://official.example/">Site Oficial ↗</a>
          <a href="https://register.example/?a=1&amp;b=2">Inscrever na Prova ↗</a>
          <a href="https://results.example/">Ver Classificações &amp; Resultados ↗</a>
        </div>
      </div>
    </body></html>"""


class ExtractTests(unittest.TestCase):
    def test_basic_fields(self):
        data = extract.extract_event(make_html())
        self.assertEqual(data["id"], 74548)
        self.assertEqual(data["slug"], "corta-mato-escolar-tomar")
        self.assertEqual(data["url"], SCHEMA["url"])
        self.assertEqual(data["title"], SCHEMA["name"])
        self.assertEqual(data["date"], "2026-11-18")  # No conversion to UTC/previous day.
        self.assertEqual(data["short_description"], SCHEMA["description"])
        self.assertEqual(data["organizer"], "Câmara Municipal de Tomar")
        self.assertEqual(data["organizer_slugs"], ["tomar"])
        self.assertEqual(data["modified_at"], "2026-11-18T10:00:00+00:00")

    def test_description_is_plain_text_and_does_not_mutate_page(self):
        page = extract.parse_html(make_html())
        before = str(page.soup)
        self.assertEqual(extract.extract_description(page), "Uma corrida & caminhada.")
        self.assertEqual(str(page.soup), before)

    def test_description_matches_descobrimentos_intro_exactly(self):
        fixtures = Path(__file__).parent / "fixtures"
        html = (fixtures / "meia-maratona-descobrimentos.html").read_text(encoding="utf-8")
        expected = (fixtures / "meia-maratona-descobrimentos-description.txt").read_text(encoding="utf-8").strip()
        self.assertEqual(extract.extract_event(html)["description"], expected)

    def test_description_skips_results_modules_before_the_introduction(self):
        fixtures = Path(__file__).parent / "fixtures"
        html = (fixtures / "meia-maratona-descobrimentos.html").read_text(encoding="utf-8")
        expected = (fixtures / "meia-maratona-descobrimentos-description.txt").read_text(encoding="utf-8").strip()
        html = html.replace(
            '<div class="eventon_desc_in">',
            '<div class="eventon_desc_in"><div class="pr-results-module">'
            '<h2>Classificações &amp; Estatísticas</h2><p>Results summary</p></div>',
        )
        self.assertEqual(extract.extract_event(html)["description"], expected)

    def test_description_stops_at_next_heading_in_older_layout(self):
        html = """<div class="evo_event_content"><div class="eventon_desc_in">
            <p>Banner before the introduction</p>
            <h2>Sobre a prova</h2>
            <p>Primeiro <strong>parágrafo</strong>, com pontuação.</p>
            <p>Segundo<br>parágrafo.</p>
            <h3>Ficha Técnica</h3><p>Not part of the introduction.</p>
            <h3>Perguntas Frequentes</h3><details><summary>Q?</summary><p>Not part of the introduction either.</p></details>
        </div></div>"""
        self.assertEqual(
            extract.extract_event(html)["description"],
            "Primeiro parágrafo, com pontuação.\n\nSegundo parágrafo.",
        )

    def test_plain_description_keeps_paragraph_breaks_but_not_nested_modules(self):
        html = """<div class="evo_event_content"><div class="eventon_desc_in">
            <p> </p><p>Primeiro <em>parágrafo</em>.</p>
            <p>Segundo &amp; último.</p>
            <div class="pr-results-module"><p>Results are not the introduction.</p></div>
        </div></div>"""
        self.assertEqual(
            extract.extract_event(html)["description"],
            "Primeiro parágrafo.\n\nSegundo & último.",
        )

    def test_description_is_null_when_only_supplementary_modules_exist(self):
        html = """<div class="evo_event_content"><div class="eventon_desc_in">
            <p><script>ignored();</script></p>
            <div class="pr-results-module"><h2>Resultados</h2><p>Statistics</p></div>
            <div class="pr-content-card"><h2>Perguntas Frequentes</h2><details><summary>Q?</summary><p>Answer</p></details></div>
        </div></div>"""
        self.assertIsNone(extract.extract_event(html)["description"])

    def test_images_support_strings_objects_and_open_graph_fallback(self):
        data = extract.extract_event(make_html())
        self.assertEqual(data["image"], "https://example.com/cover.webp")
        self.assertEqual(data["images"], ["https://example.com/cover.webp", "https://example.com/poster.webp"])
        page = extract.parse_html(make_html({"@type": "SportsEvent", "image": "https://example.com/single.jpg"}))
        self.assertEqual(extract.extract_images(page), ["https://example.com/single.jpg"])
        page = extract.parse_html(make_html({}))
        self.assertEqual(extract.extract_images(page), ["https://example.com/social.webp"])

    def test_taxonomies_are_scoped_and_known_unnormalized_slugs_are_preserved(self):
        data = extract.extract_event(make_html())
        self.assertEqual(data["categories"], ["kids", "run"])
        self.assertEqual(data["category_slugs"], ["corta-mato", "hyrox", "ocr-kids"])
        self.assertEqual(data["circuits"], ["quatro-estacoes"])
        self.assertEqual(data["circuit_slugs"], ["circuito-4-estacoes"])

    def test_regional_circuit_classes_preserve_source_and_emit_expected_ids(self):
        cases = json.loads((Path(__file__).parent / "fixtures/regional-circuit-cases.json").read_text())
        for case in cases:
            with self.subTest(event=case["event"]):
                classes = " ".join("event_type_5-" + s for s in case["source_slugs"])
                data = extract.extract_event(make_html().replace("event_type_5-circuito-4-estacoes", classes))
                self.assertEqual(data["circuit_slugs"], case["source_slugs"])
                self.assertEqual(data["circuits"], case["circuits"])

    def test_almada_aliases_do_not_duplicate_or_rewrite_historical_circuits(self):
        raw = ["trofeu-almada-atletismo", "trofeu-atletismo-de-almada", "trofeu-de-almada"]
        classes = " ".join("event_type_5-" + s for s in raw)
        data = extract.extract_event(make_html().replace("event_type_5-circuito-4-estacoes", classes))
        self.assertEqual(data["circuit_slugs"], raw)
        self.assertEqual(data["circuits"], ["trofeu-almada", "trofeu-atletismo-almada"])

    def test_unknown_circuits_still_fail_even_alongside_a_recognized_circuit(self):
        html = make_html().replace("event_type_5-circuito-4-estacoes",
                                   "event_type_5-porto-trail-series-aap event_type_5-unreviewed-new-circuit")
        with self.assertRaisesRegex(ValueError, "Unknown circuit slugs.*unreviewed-new-circuit"):
            extract.extract_event(html)

    def test_event_registration_and_results_links_are_distinct(self):
        data = extract.extract_event(make_html())
        self.assertEqual(data["event_url"], "https://official.example/")
        self.assertEqual(data["registration_url"], "https://register.example/?a=1&b=2")
        self.assertEqual(data["results_url"], "https://results.example/")
        html = '<div class="evo_event_content"><a href="https://results.example/">Resultados ↗</a></div>'
        data = extract.extract_event(html)
        self.assertEqual(data["results_url"], "https://results.example/")
        self.assertIsNone(data["event_url"])
        self.assertIsNone(data["registration_url"])

    def test_regulations_url_prefers_the_dedicated_action_button(self):
        html = """<div class="evo_event_content">
            <p><a href="https://example.com/article-rules">Consultar Regulamento</a></p>
            <div id="event_extra2">
                <a href="https://example.com/rules.pdf?a=1&amp;b=2">Ver Regulamento ↗</a>
            </div>
        </div>"""
        self.assertEqual(
            extract.extract_event(html)["regulations_url"],
            "https://example.com/rules.pdf?a=1&b=2",
        )

    def test_regulations_url_supports_equivalent_labels_and_relative_links(self):
        for label in (
            "Ver Regulamento ↗", "📄 Abrir Regulamento Oficial (PDF) →",
            "📄 Consultar Regulamento Oficial →", "Consultar Regulamento",
        ):
            with self.subTest(label=label):
                html = f"""<link rel="canonical" href="https://example.com/eventos/race/">
                    <div class="evo_event_content">
                        <a href="/files/rules.pdf">{label}</a>
                    </div>"""
                self.assertEqual(extract.extract_event(html)["regulations_url"], "https://example.com/files/rules.pdf")

    def test_regulations_url_ignores_unrelated_anchors_and_non_http_targets(self):
        html = """<a href="https://example.com/unrelated.pdf">Ver Regulamento</a>
            <div class="evo_event_content">
                <a href="#rules">Ver Regulamento</a>
                <a href="javascript:bad()">Ver Regulamento</a>
                <a href="https://example.com/register">Inscrever</a>
            </div>"""
        with self.assertRaisesRegex(ValueError, "regulations_url.*Invalid URL"):
            extract.extract_event(html)

    def test_invalid_action_links_raise(self):
        html = """<link rel="canonical" href="https://www.portugalrunning.com/eventos/test/">
            <div class="evo_event_content">
            <a href="#register">Inscrições</a>
            <a href="javascript:bad()">Resultados</a>
            <a href="http://[">Site oficial</a>
        </div>"""
        with self.assertRaisesRegex(ValueError, "event_url.*Invalid URL"):
            extract.extract_event(html)

    def test_location_and_attribute_fallback(self):
        data = extract.extract_event(make_html())
        self.assertEqual(data["location"], {
            "name": "Regimento de Infantaria 15",
            "street_address": "Estrada do Barreiro",
            "locality": "Tomar",
            "region": "Santarém",
            "country": "PT",
        })
        html = """<div class="evo_event_content">
            <span class="event_location_attrs" data-location_name="Tomar"
                data-location_address="Portugal"></span></div>"""
        self.assertEqual(extract.extract_event(html)["location"], {"name": "Tomar", "street_address": "Portugal"})

    def test_jsonld_lists_and_graphs_select_the_current_event(self):
        unrelated = {"@type": "SportsEvent", "name": "Wrong race", "url": "https://example.com/other/"}
        for schema in ([unrelated, SCHEMA], {"@graph": [unrelated, SCHEMA]}):
            with self.subTest(schema=schema):
                self.assertEqual(extract.extract_event(make_html(schema))["title"], SCHEMA["name"])

    def test_ambiguous_schemas_do_not_select_a_related_event(self):
        schemas = [{"@type": "SportsEvent", "name": "Wrong 1"}, {"@type": "Event", "name": "Wrong 2"}]
        with self.assertRaisesRegex(ValueError, "Ambiguous JSON-LD"):
            extract.extract_event(make_html(schemas))

    def test_missing_fields_are_null_or_empty_lists(self):
        data = extract.extract_event('<div class="evo_event_content"></div>')
        list_fields = {"images", "categories", "category_slugs", "circuits", "circuit_slugs", "organizer_slugs", "subevents", "faq"}
        for key, value in data.items():
            with self.subTest(key=key):
                self.assertEqual(value, [] if key in list_fields else None)

    def test_invalid_dates_abort_extraction(self):
        schema = {**SCHEMA, "startDate": "2026-02-31"}
        with self.assertRaises(ValueError):
            extract.extract_event(make_html(schema))

    def test_visible_date_fallback_uses_start_day_month_and_year(self):
        html = """<div class="evo_event_content">
            <span class="evcal_cblock" data-smon="Março" data-syr="2026">
                <span class="evo_start"><em class="date">21</em></span>
                <span class="evo_end"><em class="date">22</em></span>
            </span></div>"""
        data = extract.extract_event(html)
        self.assertEqual(data["date"], "2026-03-21")
        self.assertEqual(data["date_start"], "2026-03-21")
        self.assertIsNone(data["date_end"])  # No explicit end month/year or JSON-LD endDate.
        for invalid in (html.replace("Março", "unknown"), html.replace(">21<", ">32<")):
            with self.assertRaises(ValueError):
                extract.extract_event(invalid)

    def test_jsonld_date_takes_priority_over_visible_badge(self):
        badge = """<span class="evcal_cblock" data-smon="janeiro" data-syr="2025">
            <span class="evo_start"><em class="date">01</em></span></span>"""
        html = make_html().replace('<span class="evcal_event_title">', badge + '<span class="evcal_event_title">')
        self.assertEqual(extract.extract_event(html)["date"], "2026-11-18")

    def test_start_and_end_dates_preserve_the_published_calendar_days(self):
        for start, end, expected_start, expected_end in (
            ("2026-11-18", "2026-11-20", "2026-11-18", "2026-11-20"),
            ("2026-12-31T23:30:00-02:00", "2027-01-01T00:30:00+02:00", "2026-12-31", "2027-01-01"),
            ("2026-11-18", "2026-11-18", "2026-11-18", "2026-11-18"),
        ):
            with self.subTest(start=start, end=end):
                schema = {**SCHEMA, "startDate": start, "endDate": end}
                data = extract.extract_event(make_html(schema))
                self.assertEqual(data["date"], expected_start)
                self.assertEqual(data["date_start"], expected_start)
                self.assertEqual(data["date_end"], expected_end)

    def test_missing_end_date_is_not_copied_from_start(self):
        data = extract.extract_event(make_html())
        self.assertEqual(data["date_start"], "2026-11-18")
        self.assertIsNone(data["date_end"])

    def test_end_date_can_exist_without_a_start_date(self):
        schema = {"@type": "SportsEvent", "endDate": "2027-01-01"}
        data = extract.extract_event(make_html(schema))
        self.assertIsNone(data["date"])
        self.assertIsNone(data["date_start"])
        self.assertEqual(data["date_end"], "2027-01-01")

    def test_invalid_start_and_end_dates_raise(self):
        for value in ("2026-02-31", "not a date", "", 123, "2026-11-18T99:00"):
            for field in ("startDate", "endDate"):
                with self.subTest(value=value, field=field):
                    schema = {**SCHEMA, field: value}
                    with self.assertRaises(ValueError):
                        extract.extract_event(make_html(schema))

    def test_organizer_falls_back_to_explicit_technical_summary_label(self):
        html = """<div class="evo_event_content"><ul>
            <li class="pr-tech-snapshot-item">
                <strong class="pr-tech-snapshot-label">Entidade Organizadora</strong>
                <span class="pr-tech-snapshot-val">Associação de Atletismo</span>
            </li></ul></div>"""
        self.assertEqual(extract.extract_event(html)["organizer"], "Associação de Atletismo")

    def test_technical_fields_extract_plain_text_from_matching_rows(self):
        html = """<div class="evo_event_content"><ul class="pr-tech-snapshot-grid">
            <li class="pr-tech-snapshot-item">
                <strong class="pr-tech-snapshot-label">Perfil &amp; Relevo</strong>
                <span class="pr-tech-snapshot-val">Acidentado com <b>arribas atlânticas</b></span>
            </li>
            <li class="pr-tech-snapshot-item">
                <strong class="pr-tech-snapshot-label">Tipo de Piso</strong>
                <span class="pr-tech-snapshot-val">Trilhos costeiros, falésias
                    e caminhos de terra batida</span>
            </li>
            <li class="pr-tech-snapshot-item">
                <strong class="pr-tech-snapshot-label">Logística &amp; Apoio</strong>
                <span class="pr-tech-snapshot-val">Secretariado &amp; banhos<br>
                    <a href="https://example.com/">Pavilhão Municipal</a></span>
            </li>
        </ul></div>"""
        expected = {
            "terrain_profile": "Acidentado com arribas atlânticas",
            "surface_type": "Trilhos costeiros, falésias e caminhos de terra batida",
            "logistics_support": "Secretariado & banhos Pavilhão Municipal",
        }
        data = extract.extract_event(html)
        for field, value in expected.items():
            self.assertEqual(data[field], value)
        page = extract.parse_html(html)
        before = str(page.soup)
        self.assertEqual(extract.extract_terrain_profile(page), expected["terrain_profile"])
        self.assertEqual(extract.extract_surface_type(page), expected["surface_type"])
        self.assertEqual(extract.extract_logistics_support(page), expected["logistics_support"])
        self.assertEqual(str(page.soup), before)

    def test_technical_labels_ignore_case_accents_and_whitespace(self):
        for label, field in (
            ("  PERFIL &amp;   RELEVO ", "terrain_profile"),
            ("tipo&nbsp;de   piso", "surface_type"),
            (" LOGISTICA &amp;   APOIO ", "logistics_support"),
        ):
            with self.subTest(label=label):
                html = f"""<div class="evo_event_content">
                    <div class="pr-tech-snapshot-item">
                        <strong class="pr-tech-snapshot-label">{label}</strong>
                        <span class="pr-tech-snapshot-val">Não detalhado</span>
                    </div></div>"""
                self.assertEqual(extract.extract_event(html)[field], "Não detalhado")

    def test_technical_fields_ignore_unlabelled_prose_and_rows_outside_event(self):
        html = '<div class="evo_event_content"><p>Tipo de Piso: asfalto</p></div>'
        for label in ("Perfil &amp; Relevo", "Tipo de Piso", "Logística &amp; Apoio"):
            html += f"""<div class="pr-tech-snapshot-item">
                <strong class="pr-tech-snapshot-label">{label}</strong>
                <span class="pr-tech-snapshot-val">Unrelated event</span></div>"""
        data = extract.extract_event(html)
        for field in ("terrain_profile", "surface_type", "logistics_support"):
            self.assertIsNone(data[field])

    def test_present_technical_rows_with_missing_or_empty_values_raise(self):
        for label, field in (
            ("Perfil &amp; Relevo", "terrain_profile"),
            ("Tipo de Piso", "surface_type"),
            ("Logística &amp; Apoio", "logistics_support"),
        ):
            for value in ("", '<span class="pr-tech-snapshot-val"> &nbsp; </span>'):
                with self.subTest(label=label, value=value):
                    html = f"""<div class="evo_event_content">
                        <div class="pr-tech-snapshot-item">
                            <strong class="pr-tech-snapshot-label">{label}</strong>
                            {value}
                        </div></div>"""
                    with self.assertRaisesRegex(ValueError, field):
                        extract.extract_event(html)

    def test_id_fallbacks(self):
        for html in (
            '<div class="evo_event_content" data-event_id="42"></div>',
            '<div class="evo_event_content"><span data-event_id="42"></span></div>',
            '<link href="https://www.portugalrunning.com/wp-json/wp/v2/ajde_events/42"><div class="evo_event_content"></div>',
        ):
            with self.subTest(html=html):
                self.assertEqual(extract.extract_event(html)["id"], 42)

    def test_block_pages_are_rejected(self):
        for html in ('{"error":"bot_access_denied"}', "<html><h1>Access denied</h1></html>"):
            with self.subTest(html=html), self.assertRaises(ValueError):
                extract.extract_event(html)

    def test_writes_sibling_json_deterministically_without_changing_html(self):
        with tempfile.TemporaryDirectory() as directory:
            page = Path(directory) / "race" / "page.html"
            page.parent.mkdir()
            html = make_html()
            page.write_text(html, encoding="utf-8")
            data = extract.extract_file(page)
            output = page.with_name("data.json")
            original = output.read_bytes()
            self.assertEqual(json.loads(original), data)
            self.assertIn("Câmara".encode(), original)
            extract.extract_file(page)
            self.assertEqual(output.read_bytes(), original)
            self.assertEqual(page.read_text(encoding="utf-8"), html)
            self.assertFalse(page.with_name("data.json.tmp").exists())

    def test_cli_stops_after_first_failure_and_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for slug, html in (("a-bad", "<html>Denied</html>"), ("b-good", make_html())):
                folder = root / slug
                folder.mkdir()
                (folder / "page.html").write_text(html, encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", str(Path(extract.__file__)), str(root)],
                text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("a-bad/page.html", result.stderr)
            self.assertNotIn("b-good", result.stdout)
            self.assertFalse((root / "a-bad" / "data.json").exists())
            self.assertFalse((root / "b-good" / "data.json").exists())

    def test_cli_rejects_missing_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, "-B", str(Path(extract.__file__)), str(Path(directory) / "missing")],
                text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("No page.html files", result.stderr)


if __name__ == "__main__":
    unittest.main()
