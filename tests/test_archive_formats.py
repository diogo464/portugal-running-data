"""Regression cases from the remaining cached event pages."""
from datetime import date
import json
import unittest

import extract
from subevents import extract_schedule_dates, parse_pricing_phase, split_pricing_rows


def page(body='', *, schema=None):
    ld = '' if schema is None else f'<script type="application/ld+json">{json.dumps(schema)}</script>'
    return f'{ld}<div class="evo_event_content"><div class="eventon_desc_in">{body}</div></div>'


class ArchiveFormatsTests(unittest.TestCase):
    def test_race_date_formats_validate_calendar_and_weekday(self):
        for val, year, expected in [('9-10 Out', 2026, ('2026-10-09', '2026-10-10')),
                                    ('27–28 Fev', 2027, ('2027-02-27', '2027-02-28'))]:
            self.assertEqual(extract_schedule_dates({'date': val}, date(year, 1, 1)), dict(zip(('date','date_end'), expected)))
        for val, result in [('6 Fev (Sáb)', '2027-02-06'), ('7 Mar (Dom)', '2027-03-07')]:
            self.assertEqual(extract_schedule_dates({'date': val}, date(2027,1,1)), {'date':result})
        for val in ('6 Fev (Dom)', '6 Fev (X)', '10-9 Out', '28–30 Fev'):
            with self.subTest(val=val), self.assertRaises(ValueError):
                extract_schedule_dates({'date': val}, date(2027,1,1))

    def test_qualified_pricing_preserves_source_and_validates_milestones(self):
        for price in ('215 € (Sorteio: 1 out a 12 nov 2026 | Resultados: 3 dez 2026)',
                      '260 USD Internacional | 250 USD EUA (Candidaturas: 8 a 29 out 2026)',
                      '260 USD Internacional | 250 USD EUA (Sorteio: resultados a 8 dez 2026)',
                      '£59 a £70 (prazo limite de registo a 01/09/2027)', '18.00 € (05/12 (sujeito a vagas))',
                      '17,00 € (presencial a 05/12)', '15,00 € (até 04/01/2027 às 24:00)'):
            with self.subTest(price=price):
                self.assertEqual(split_pricing_rows(price), [price])
                self.assertEqual(parse_pricing_phase(price, date(2027,12,5)),
                                 {'name':None, 'price':price, 'until':None, 'after':None})
        for note in ('Candidaturas: 29 a 8 out 2026', 'Sorteio: 1 out a 12 nov 2026 | Resultados: 1 nov 2026',
                     'presencial a 31/02', '31/02 (sujeito a vagas)', 'prazo limite de registo a 00/10/2027',
                     'até 04/01/2027 às 24:01', 'até 04/01/2027 às 25:00'):
            with self.subTest(note=note), self.assertRaises(ValueError):
                parse_pricing_phase(f'10 € ({note})', date(2027,1,9))

    def test_unlabelled_event_day_never_invented_as_price_cutoff(self):
        row = 'Após 1 de Dezembro: 15.00 € (sem t-shirt) (19/12/2026)'
        self.assertEqual(parse_pricing_phase(row, date(2026,12,19)), {
            'name':'Após 1 de Dezembro', 'price':'15.00 € (sem t-shirt) (19/12/2026)', 'until':None, 'after':None,
            'review_reason':'unlabelled_event_day_after_kit_cutoff'})
        for changed in (row.replace('19/12','18/12'),row.replace('19/12','após 19/12')):
            with self.assertRaisesRegex(ValueError, 'Conflicting pricing'):
                parse_pricing_phase(changed, date(2026,12,19))

    def test_only_recognized_nonintro_layouts_allow_missing_prose(self):
        for body in ('<p></p><ul><li>Corrida: 10 km</li></ul>', '<div class="pr-expired-notice">Já decorreu.</div>',
                     '<div class="pr-past-evergreen-notice">Edição passada</div>'):
            self.assertIsNone(extract.extract_event(page(body))['description'])
        for body in ('<ul><li>Unknown content</li></ul>', '<div class="pr-expired-notice">Past</div><section>New layout</section>'):
            with self.assertRaisesRegex(ValueError, 'introduction layout'):
                extract.extract_event(page(body))

    def test_regulation_links_encode_only_literal_path_spaces(self):
        link = lambda href: extract.extract_regulations_url(extract.parse_html(page(f'<a href="{href}">Ver Regulamento</a>')))
        self.assertEqual(link('https://example.org/A%20B  C.pdf?v=1'), 'https://example.org/A%20B%20%20C.pdf?v=1')
        for url in ('https://example.org/A.pdf?a=b c', 'https://bad host/doc.pdf', 'https://user:pass@example.org/A B.pdf',
                    'https://example.org/a\tb.pdf', 'ftp://example.org/A B.pdf'):
            with self.subTest(url=url), self.assertRaises(ValueError): link(url)

    def test_results_offer_is_evidence_not_a_program(self):
        offer = {'@type':'Offer','name':'Hyundai Meia Maratona','price':'73.00','priceCurrency':'EUR'}
        schema = {'@type':'SportsEvent','offers':offer}
        results = '<div class="pr-results-module"><h2>Resultados</h2></div>'
        data = extract.extract_event(page(results,schema=schema))
        self.assertEqual(data['source_offers'], {'source':'json-ld','offers':[offer]})
        self.assertEqual(data['subevents'], [])
        for body, ld in [(results, {**schema,'subEvent':{'@type':'Event'}}),(results+'<section>Missing program</section>',schema),('',schema)]:
            with self.assertRaisesRegex(ValueError, 'no supported HTML race program'):
                extract.extract_event(page(body,schema=ld))

    def test_faq_is_ordered_plain_text_and_prefers_visible_event_content(self):
        pairs = '<details><summary>Quando?</summary><div><p>Dia <b>1</b>.</p><p>Às 10:00.</p></div></details><details><summary>Onde?</summary><p>Faro.</p></details>'
        faq = {'@type':'FAQPage', 'mainEntity':[{'@type':'Question','name':'Fallback?',
                                                'acceptedAnswer':{'@type':'Answer','text':'<b>Aqui</b>.'}}]}
        body = '<p>Intro.</p><section><div><h2>Perguntas Frequentes</h2><p>Sobre a prova</p></div><div>'+pairs+'</div></section>'
        result = extract.extract_event(page(body,schema={'@graph':[faq]}))
        self.assertEqual(result['faq'], [{'question':'Quando?', 'answer':'Dia 1.\nÀs 10:00.'},{'question':'Onde?', 'answer':'Faro.'}])
        self.assertEqual(result['description'], 'Intro.')
        self.assertEqual(extract.extract_event(page(schema=faq))['faq'], [{'question':'Fallback?', 'answer':'Aqui.'}])
        self.assertEqual(extract.extract_event(page())['faq'], [])
        only_faq = extract.extract_event(page(body.replace('<p>Intro.</p>', '')))
        self.assertIsNone(only_faq['description'])
        self.assertEqual(only_faq['faq'], result['faq'])
        for broken in (pairs.replace('Onde?', ''), pairs.replace('<p>Faro.</p>', ''), '<div>unknown</div>'):
            with self.assertRaisesRegex(ValueError, '(?i)FAQ'):
                extract.extract_event(page(body.replace(pairs, broken),schema=faq))
